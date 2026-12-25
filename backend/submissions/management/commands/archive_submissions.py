import hashlib
from datetime import timedelta
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from submissions.blob_archive import (
    ensure_bytes_uploaded,
    ensure_file_uploaded,
)
from submissions.models import LearnerSubmission

from django.db.models import OuterRef, Subquery

import pdfplumber

import logging

class Command(BaseCommand):
    help = (
        "Archive eligible completed submissions to Azure Blob. "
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

    def handle(self, *args, **options):
        logging.getLogger("azure").setLevel(logging.WARNING)
        cutoff = timezone.localdate() - timedelta(days=7)
        upload = options["upload"]
        limit = options["limit"]

        if limit is not None and limit <= 0:
            raise CommandError("--limit must be greater than zero.")

        if upload and limit is None:
            raise CommandError(
                "An explicit --limit is required for archive uploads."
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
                status=LearnerSubmission.Status.COMPLETED,
                archive_verified_at__isnull=True,
            )
            .order_by("submitted_at", "id")
        )

        if options["cohort_code"]:
            queryset = queryset.filter(
                context__cohort__cohort_code=options["cohort_code"]
            )

        if options["submission_id"]:
            queryset = queryset.filter(
                id=options["submission_id"]
            )

        without_pdf = queryset.filter(submitted_file="").count()

        queryset = queryset.exclude(submitted_file="")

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
            f"Excluded submissions without retained PDF: {without_pdf}"
        )

        processed = 0
        verified = 0
        pdf_count = 0
        page_count = 0
        images_not_retained = 0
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
                local_path = submission.submitted_file.path

                if not Path(local_path).is_file():
                    raise RuntimeError(
                        "Retained PDF is missing locally."
                    )

                sha256 = self._sha256_file(local_path)

                if (
                    submission.content_sha256
                    and submission.content_sha256 != sha256
                ):
                    raise RuntimeError(
                        "Local PDF content hash does not match "
                        "the submission record."
                    )

                blob_name = f"files/{sha256}.pdf"

                if (
                    submission.archive_blob_name
                    and submission.archive_blob_name != blob_name
                ):
                    raise RuntimeError(
                        "Existing PDF archive reference does not match."
                    )

                pages = (
                    submission.pages
                    .only(
                        "id",
                        "submission_id",
                        "page_number",
                        "image_data",
                        "image_mime_type",
                        "archive_blob_name",
                    )
                    .order_by("page_number")
                )

                with pdfplumber.open(local_path) as pdf:
                    actual_pdf_page_count = len(pdf.pages)

                expected_page_rows = list(
                    pages.values_list("id", "page_number")
                )

                expected_page_ids = [
                    page_id
                    for page_id, _ in expected_page_rows
                ]

                expected_page_numbers = [
                    page_number
                    for _, page_number in expected_page_rows
                ]

                if actual_pdf_page_count <= 0:
                    raise RuntimeError(
                        "PDF contains no valid pages."
                    )

                if expected_page_numbers != list(
                    range(1, actual_pdf_page_count + 1)
                ):
                    self.stdout.write(
                        self.style.WARNING(
                            f"PDF contains {actual_pdf_page_count} pages, "
                            f"but {len(expected_page_numbers)} page records "
                            "are retained. Archiving existing data only."
                        )
                    )

                if submission.page_count != actual_pdf_page_count:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Stored page_count={submission.page_count}; "
                            f"actual PDF pages={actual_pdf_page_count}. "
                            "Using verified PDF page count."
                        )
                    )

                ensure_file_uploaded(
                    blob_name,
                    local_path,
                    "application/pdf",
                )

                pdf_count += 1

                for page in pages.iterator(chunk_size=5):
                    if not page.image_data:
                        if page.archive_blob_name:
                            raise RuntimeError(
                                f"Page {page.page_number} has an existing "
                                "archive reference but no local image "
                                "available for verification."
                            )

                        self.stdout.write(
                            f"  Page {page.page_number}: "
                            "No retained local image. Skipped."
                        )
                        images_not_retained += 1
                        continue

                    image_blob_name = (
                        f"pages/{submission.id}/{page.id}.webp"
                    )

                    if (
                        page.archive_blob_name
                        and page.archive_blob_name != image_blob_name
                    ):
                        raise RuntimeError(
                            "Existing page archive reference "
                            "does not match."
                        )

                    ensure_bytes_uploaded(
                        image_blob_name,
                        bytes(page.image_data),
                        page.image_mime_type or "image/webp",
                    )

                    updated = submission.pages.filter(
                        id=page.id,
                        image_data=page.image_data,
                    ).update(
                        archive_blob_name=image_blob_name
                    )

                    if updated != 1:
                        raise RuntimeError(
                            "Page changed during archiving."
                        )

                    page_count += 1

                if self._sha256_file(local_path) != sha256:
                    raise RuntimeError(
                        "PDF changed during archiving."
                    )

                current_page_ids = list(
                    submission.pages
                    .order_by("page_number")
                    .values_list("id", flat=True)
                )

                if current_page_ids != expected_page_ids:
                    raise RuntimeError(
                        "Submission pages changed during archiving."
                    )

                if not LearnerSubmission.objects.filter(
                    id=submission.id,
                ).filter(
                    id=Subquery(latest_attempt_id),
                ).exists():
                    raise RuntimeError(
                        "A newer submission was accepted during archiving."
                    )

                updated = LearnerSubmission.objects.filter(
                    id=submission.id,
                    status=LearnerSubmission.Status.COMPLETED,
                    submitted_file=file_name,
                    page_count=submission.page_count,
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
                    self.style.SUCCESS("  Archive verified")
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
        self.stdout.write(f"Verified submissions: {verified}")
        self.stdout.write(f"Verified PDFs: {pdf_count}")
        self.stdout.write(f"Verified page images: {page_count}")
        self.stdout.write(f"Failures: {failures}")
        self.stdout.write(
            "No local files or database image data were deleted."
        )
        self.stdout.write(
            f"Page images not retained locally: {images_not_retained}"
        )

        if failures:
            raise CommandError(
                "One or more submissions could not be archived."
            )