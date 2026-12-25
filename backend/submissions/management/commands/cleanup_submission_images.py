from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.db.models.functions import Length
from django.utils import timezone

from submissions.models import LearnerSubmission, SubmissionPage


class Command(BaseCommand):
    help = (
        "Clear unnecessary rendered images from completed submissions. "
        "Preserves original PDFs, extracted text, page records, "
        "academic results and submission history. "
        "Dry-run by default."
    )

    def add_arguments(self, parser):
        parser.add_argument("--cohort-code", default=None)
        parser.add_argument("--submission-id", default=None)
        parser.add_argument("--limit", type=int, default=None)
        parser.add_argument("--apply", action="store_true")

    def _retained_images(self):
        return (
            SubmissionPage.objects
            .filter(
                image_data__isnull=False,
                archive_blob_name="",
            )
            .exclude(image_data=b"")
        )

    def handle(self, *args, **options):
        apply_cleanup = options["apply"]
        limit = options["limit"]

        if limit is not None and limit <= 0:
            raise CommandError(
                "--limit must be greater than zero."
            )

        if apply_cleanup and limit is None:
            raise CommandError(
                "An explicit --limit is required for cleanup."
            )

        cutoff = timezone.now() - timedelta(hours=24)

        retained_images = self._retained_images().filter(
            submission_id=OuterRef("pk")
        )

        queryset = (
            LearnerSubmission.objects
            .filter(
                status=LearnerSubmission.Status.COMPLETED,
                completed_at__lte=cutoff,
            )
            .filter(
                Q(requires_faculty_approval=False)
                | Q(faculty_approved_at__isnull=False)
            )
            .filter(
                Exists(retained_images)
            )
            .order_by("completed_at", "id")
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

        total_candidates = queryset.count()

        effective_limit = (
            limit if limit is not None else 10
        )

        submission_ids = list(
            queryset.values_list(
                "id", flat=True
            )[:effective_limit]
        )

        self.stdout.write(
            f"Mode: {'CLEANUP' if apply_cleanup else 'DRY-RUN'}"
        )

        self.stdout.write(
            f"Completed before: {cutoff}"
        )

        self.stdout.write(
            f"Total eligible submissions: {total_candidates}"
        )

        self.stdout.write(
            f"Selected submissions: {len(submission_ids)}"
        )

        processed = 0
        images_selected = 0
        images_cleared = 0
        selected_bytes = 0
        skipped = 0

        for submission_id in submission_ids:
            with transaction.atomic():
                submission = (
                    queryset
                    .filter(id=submission_id)
                    .select_for_update(
                        of=("self",),
                        skip_locked=True,
                    )
                    .first()
                )

                if submission is None:
                    skipped += 1
                    continue

                images = self._retained_images().filter(
                    submission_id=submission.id
                )

                stats = images.aggregate(
                    count=Count("id"),
                    total_bytes=Sum(
                        Length("image_data")
                    ),
                )

                image_count = stats["count"] or 0
                image_bytes = stats["total_bytes"] or 0

                self.stdout.write(
                    f"{submission.id} | "
                    f"images={image_count} | "
                    f"size={image_bytes / (1024 * 1024):.2f} MiB"
                )

                processed += 1
                images_selected += image_count
                selected_bytes += image_bytes

                if apply_cleanup:
                    cleared = images.update(
                        image_data=None
                    )

                    images_cleared += cleared

        self.stdout.write("")
        self.stdout.write(
            f"Processed submissions: {processed}"
        )
        self.stdout.write(
            f"Images selected: {images_selected}"
        )
        self.stdout.write(
            f"Images cleared: {images_cleared}"
        )
        self.stdout.write(
            f"Selected image data: "
            f"{selected_bytes / (1024 * 1024):.2f} MiB"
        )
        self.stdout.write(
            f"Skipped submissions: {skipped}"
        )

        self.stdout.write(
            "Original PDFs, extracted text, page records, "
            "grades and submission history were preserved."
        )