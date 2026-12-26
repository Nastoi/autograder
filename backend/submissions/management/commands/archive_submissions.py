import hashlib
import logging
import re
from datetime import timedelta
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db.models import OuterRef, Q, Subquery
from django.utils import timezone

from submissions.blob_archive import (
    ensure_file_uploaded,
    get_container_client,
)
from submissions.models import LearnerSubmission

from submissions.blob_archive import archive_job_lock
from submissions.archive_policy import ARCHIVABLE_STATUSES

class Command(BaseCommand):
    help = (
        "Archive the latest eligible submission PDFs to Azure Blob. "
        "Dry-run by default. Does not delete local data."
    )

    def add_arguments(self, parser):
        parser.add_argument("--cohort-code", default=None)
        parser.add_argument("--submission-id", default=None)
        parser.add_argument("--limit", type=int, default=None)
        parser.add_argument("--upload", action="store_true")

    def _sha256_file(self, path):
        digest = hashlib.sha256()

        with open(path, "rb") as handle:
            for chunk in iter(
                lambda: handle.read(1024 * 1024),
                b"",
            ):
                digest.update(chunk)

        return digest.hexdigest()

    def _verify_archived_pdf(self, submission):
        blob_name = submission.archive_blob_name

        match = re.fullmatch(
            r"files/([0-9a-f]{64})\.pdf",
            blob_name,
        )

        if not match:
            raise RuntimeError(
                "Invalid archived PDF reference."
            )

        expected_sha256 = match.group(1)

        if (
            submission.content_sha256
            and submission.content_sha256 != expected_sha256
        ):
            raise RuntimeError(
                "Archived PDF hash does not match "
                "the submission record."
            )

        blob = get_container_client().get_blob_client(
            blob_name
        )

        props = blob.get_blob_properties()

        digest = hashlib.sha256()
        downloaded_size = 0

        for chunk in blob.download_blob().chunks():
            digest.update(chunk)
            downloaded_size += len(chunk)

        if downloaded_size != props.size:
            raise RuntimeError(
                "Archived PDF size verification failed."
            )

        if digest.hexdigest() != expected_sha256:
            raise RuntimeError(
                "Archived PDF content verification failed."
            )

        return blob_name

    @archive_job_lock()
    def handle(self, *args, **options):
        logging.getLogger("azure").setLevel(
            logging.WARNING
        )

        cutoff = timezone.localdate() - timedelta(days=7)
        upload = options["upload"]
        limit = options["limit"]

        if limit is not None and limit <= 0:
            raise CommandError(
                "--limit must be greater than zero."
            )

        if upload and limit is None:
            raise CommandError(
                "An explicit --limit is required "
                "for archive uploads."
            )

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
            LearnerSubmission.objects
            .select_related("context__cohort")
            .filter(
                id=Subquery(latest_attempt_id),
                context__cohort__end_date__lte=cutoff,
                status__in=ARCHIVABLE_STATUSES,
                archive_verified_at__isnull=True,
            )
            .order_by("submitted_at", "id")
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

        no_pdf_reference = (
            (
                Q(submitted_file="")
                | Q(submitted_file__isnull=True)
            )
            & Q(archive_blob_name="")
        )

        without_pdf = queryset.filter(
            no_pdf_reference
        ).count()

        queryset = queryset.exclude(no_pdf_reference)

        if limit is not None:
            queryset = queryset[:limit]

        self.stdout.write(
            f"Archive cutoff cohort end date: {cutoff}"
        )

        self.stdout.write(
            f"Mode: {'UPLOAD' if upload else 'DRY-RUN'}"
        )

        self.stdout.write(
            f"Candidate submissions: {queryset.count()}"
        )

        self.stdout.write(
            f"Excluded submissions without PDF references: "
            f"{without_pdf}"
        )

        processed = 0
        verified = 0
        failures = 0

        for submission in queryset.iterator(chunk_size=10):
            processed += 1

            self.stdout.write(
                f"{submission.id} | "
                f"{submission.context.cohort.cohort_code} | "
                f"attempt={submission.attempt_number}"
            )

            if not upload:
                continue

            try:
                file_name = submission.submitted_file.name

                local_path = (
                    submission.submitted_file.path
                    if submission.submitted_file
                    else None
                )

                if local_path and Path(local_path).is_file():
                    sha256 = self._sha256_file(local_path)

                    if (
                        submission.content_sha256
                        and submission.content_sha256 != sha256
                    ):
                        raise RuntimeError(
                            "Local PDF content hash does not "
                            "match the submission record."
                        )

                    blob_name = f"files/{sha256}.pdf"

                    if (
                        submission.archive_blob_name
                        and submission.archive_blob_name
                        != blob_name
                    ):
                        raise RuntimeError(
                            "Existing PDF archive reference "
                            "does not match."
                        )

                    ensure_file_uploaded(
                        blob_name,
                        local_path,
                        "application/pdf",
                    )

                    if self._sha256_file(local_path) != sha256:
                        raise RuntimeError(
                            "PDF changed during archiving."
                        )

                elif submission.archive_blob_name:
                    blob_name = self._verify_archived_pdf(
                        submission
                    )

                else:
                    raise RuntimeError(
                        "Retained PDF could not be found."
                    )

                if not (
                    LearnerSubmission.objects
                    .filter(id=submission.id)
                    .filter(id=Subquery(latest_attempt_id))
                    .exists()
                ):
                    raise RuntimeError(
                        "A newer submission was accepted "
                        "during archiving."
                    )

                updated = LearnerSubmission.objects.filter(
                    id=Subquery(latest_attempt_id),
                ).filter(
                    id=submission.id,
                    status=submission.status,
                    content_sha256=submission.content_sha256,
                    submitted_file=file_name,
                    archive_blob_name=(
                        submission.archive_blob_name
                    ),
                    archive_verified_at__isnull=True,
                    context__cohort__end_date__lte=cutoff,
                ).update(
                    archive_blob_name=blob_name,
                    archive_verified_at=timezone.now(),
                )

                if updated != 1:
                    raise RuntimeError(
                        "Submission changed during archiving."
                    )

                verified += 1

                self.stdout.write(
                    self.style.SUCCESS(
                        "  PDF archive verified"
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
        self.stdout.write(f"Processed: {processed}")
        self.stdout.write(
            f"Verified PDF archives: {verified}"
        )
        self.stdout.write(f"Failures: {failures}")

        self.stdout.write(
            "No local files or database image data were deleted."
        )

        if failures:
            raise CommandError(
                "One or more PDFs could not be archived."
            )