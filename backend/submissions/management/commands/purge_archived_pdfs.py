import hashlib
import logging
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import OuterRef, Q, Subquery
from django.utils import timezone

from submissions.blob_archive import get_container_client
from submissions.models import LearnerSubmission

from submissions.blob_archive import archive_job_lock

class Command(BaseCommand):
    help = (
        "Remove verified archived PDFs from local storage. "
        "Preserves submission records and original file references. "
        "Dry-run by default."
    )

    def add_arguments(self, parser):
        parser.add_argument("--cohort-code", default=None)
        parser.add_argument("--submission-id", default=None)
        parser.add_argument("--limit", type=int, default=None)
        parser.add_argument("--apply", action="store_true")

    def _sha256_file(self, path):
        digest = hashlib.sha256()

        with open(path, "rb") as handle:
            for chunk in iter(
                lambda: handle.read(1024 * 1024),
                b"",
            ):
                digest.update(chunk)

        return digest.hexdigest()

    def _verify_pdf(self, submission, path):
        local_hash = self._sha256_file(path)

        expected_blob_name = f"files/{local_hash}.pdf"

        if submission.archive_blob_name != expected_blob_name:
            raise RuntimeError(
                "Local PDF does not match its archive reference."
            )

        if (
            submission.content_sha256
            and submission.content_sha256 != local_hash
        ):
            raise RuntimeError(
                "Local PDF does not match the submission hash."
            )

        blob = get_container_client().get_blob_client(
            submission.archive_blob_name
        )

        props = blob.get_blob_properties()

        if props.size != path.stat().st_size:
            raise RuntimeError(
                "Archived PDF size does not match local PDF."
            )

        digest = hashlib.sha256()

        for chunk in blob.download_blob().chunks():
            digest.update(chunk)

        if digest.hexdigest() != local_hash:
            raise RuntimeError(
                "Archived PDF content verification failed."
            )

        return local_hash


    @archive_job_lock()
    def handle(self, *args, **options):
        logging.getLogger("azure").setLevel(
            logging.WARNING
        )

        apply_cleanup = options["apply"]
        limit = options["limit"]

        if limit is not None and limit <= 0:
            raise CommandError(
                "--limit must be greater than zero."
            )

        if apply_cleanup and limit is None:
            raise CommandError(
                "An explicit --limit is required for deletion."
            )

        cutoff = timezone.localdate() - timedelta(days=7)

        completed_cutoff = (
            timezone.now() - timedelta(hours=24)
        )

        media_root = Path(
            settings.MEDIA_ROOT
        ).resolve()

        latest_attempt_id = (
            LearnerSubmission.objects.filter(
                learner_id=OuterRef("learner_id"),
                context__cohort_id=OuterRef(
                    "context__cohort_id"
                ),
                assignment_level__assignment_id=OuterRef(
                    "assignment_level__assignment_id"
                ),
            )
            .order_by(
                "-attempt_number",
                "-submitted_at",
            )
            .values("id")[:1]
        )

        queryset = (
            LearnerSubmission.objects.filter(
                id=Subquery(latest_attempt_id),
                context__cohort__end_date__lte=cutoff,
                status=LearnerSubmission.Status.COMPLETED,
                completed_at__lte=completed_cutoff,
                archive_verified_at__isnull=False,
            )
            .filter(
                Q(requires_faculty_approval=False)
                | Q(faculty_approved_at__isnull=False)
            )
            .exclude(archive_blob_name="")
            .exclude(submitted_file="")
            .order_by("archive_verified_at", "id")
        )

        if options["cohort_code"]:
            queryset = queryset.filter(
                context__cohort__cohort_code=options[
                    "cohort_code"
                ]
            )

        if options["submission_id"]:
            queryset = queryset.filter(
                id=options["submission_id"]
            )

        effective_limit = (
            limit if limit is not None else 10
        )

        self.stdout.write(
            f"Mode: {'PURGE' if apply_cleanup else 'DRY-RUN'}"
        )

        selected = 0
        removed = 0
        missing = 0
        skipped = 0
        failures = 0
        removed_bytes = 0

        for submission in queryset.iterator(chunk_size=20):
            if selected >= effective_limit:
                break

            try:
                path = Path(
                    submission.submitted_file.path
                )

                if not path.is_file():
                    missing += 1
                    continue

                if (
                    path.is_symlink()
                    or not path.resolve().is_relative_to(
                        media_root
                    )
                ):
                    raise RuntimeError(
                        "PDF path is outside allowed media storage."
                    )

                selected += 1

                file_name = submission.submitted_file.name
                file_size = path.stat().st_size

                self.stdout.write(
                    f"{submission.id} | "
                    f"size={file_size / (1024 * 1024):.2f} MiB"
                )

                if LearnerSubmission.objects.filter(
                    submitted_file=file_name
                ).exclude(id=submission.id).exists():
                    skipped += 1

                    self.stdout.write(
                        "  Shared PDF reference. Skipped."
                    )

                    continue

                if not apply_cleanup:
                    continue

                verified_hash = self._verify_pdf(
                    submission,
                    path,
                )

                with transaction.atomic():
                    current = (
                        queryset
                        .filter(id=submission.id)
                        .select_for_update(
                            of=("self",),
                            skip_locked=True,
                        )
                        .first()
                    )

                    if current is None:
                        skipped += 1
                        continue

                    if (
                        current.submitted_file.name != file_name
                        or current.archive_blob_name
                        != submission.archive_blob_name
                    ):
                        raise RuntimeError(
                            "Submission changed during verification."
                        )

                    if LearnerSubmission.objects.filter(
                        submitted_file=file_name
                    ).exclude(id=submission.id).exists():
                        skipped += 1
                        continue

                    if not path.is_file():
                        missing += 1
                        continue

                    if self._sha256_file(path) != verified_hash:
                        raise RuntimeError(
                            "Local PDF changed during verification."
                        )

                    path.unlink()

                    removed += 1
                    removed_bytes += file_size

                self.stdout.write(
                    self.style.SUCCESS(
                        "  Verified local PDF removed."
                    )
                )

            except Exception as exc:
                failures += 1

                self.stderr.write(
                    f"  FAILED: {type(exc).__name__}"
                )

                if isinstance(exc, RuntimeError):
                    self.stderr.write(str(exc))

        self.stdout.write("")
        self.stdout.write(
            f"Selected local PDFs: {selected}"
        )
        self.stdout.write(
            f"Local PDFs removed: {removed}"
        )
        self.stdout.write(
            f"Local PDFs already absent: {missing}"
        )
        self.stdout.write(
            f"Skipped submissions: {skipped}"
        )
        self.stdout.write(
            f"REMOVED SIZE: "
            f"{removed_bytes / (1024 * 1024):.2f} MiB"
        )
        self.stdout.write(
            f"Failures: {failures}"
        )
        self.stdout.write(
            "Database records, file references and "
            "academic results were retained."
        )

        if failures:
            raise CommandError(
                "One or more local PDFs could not be removed."
            )