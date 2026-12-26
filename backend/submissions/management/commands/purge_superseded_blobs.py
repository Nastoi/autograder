import hashlib
import logging
import re
from datetime import timedelta

from azure.core import MatchConditions
from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob import BlobServiceClient

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F, OuterRef, Subquery
from django.utils import timezone

from submissions.blob_archive import (
    archive_job_lock,
    get_container_client,
)
from submissions.models import LearnerSubmission

from submissions.archive_policy import ARCHIVABLE_STATUSES

class Command(BaseCommand):
    help = (
        "Remove superseded archived PDFs after verifying "
        "their replacement archives. Dry-run by default."
    )

    def add_arguments(self, parser):
        parser.add_argument("--cohort-code", default=None)
        parser.add_argument("--submission-id", default=None)
        parser.add_argument("--limit", type=int, default=None)
        parser.add_argument("--apply", action="store_true")

    def _check_soft_delete(self):
        client = BlobServiceClient.from_connection_string(
            settings.AZURE_BLOB_CONNECTION_STRING
        )

        props = client.get_service_properties()
        policy = props["delete_retention_policy"]

        if not policy.enabled or (policy.days or 0) < 7:
            raise CommandError(
                "Blob cleanup requires soft delete "
                "with at least seven days retention."
            )

    def _verify_replacement(self, submission):
        match = re.fullmatch(
            r"files/([0-9a-f]{64})\.pdf",
            submission.archive_blob_name,
        )

        if not match:
            raise RuntimeError(
                "Invalid replacement archive reference."
            )

        expected_hash = match.group(1)

        if (
            submission.content_sha256
            and submission.content_sha256 != expected_hash
        ):
            raise RuntimeError(
                "Replacement archive hash does not match "
                "the submission record."
            )

        blob = get_container_client().get_blob_client(
            submission.archive_blob_name
        )

        props = blob.get_blob_properties()

        digest = hashlib.sha256()
        size = 0

        for chunk in blob.download_blob().chunks():
            digest.update(chunk)
            size += len(chunk)

        if (
            size != props.size
            or digest.hexdigest() != expected_hash
        ):
            raise RuntimeError(
                "Replacement PDF verification failed."
            )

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
                "An explicit --limit is required for cleanup."
            )

        if apply_cleanup:
            self._check_soft_delete()

        cutoff = timezone.localdate() - timedelta(days=7)

        latest_attempt = (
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
        )

        queryset = (
            LearnerSubmission.objects
            .filter(
                context__cohort__end_date__lte=cutoff,
            )
            .exclude(archive_blob_name="")
            .annotate(
                latest_id=Subquery(
                    latest_attempt.values("id")[:1]
                ),
                latest_status=Subquery(
                    latest_attempt.values("status")[:1]
                ),
                latest_verified_at=Subquery(
                    latest_attempt.values(
                        "archive_verified_at"
                    )[:1]
                ),
                latest_blob_name=Subquery(
                    latest_attempt.values(
                        "archive_blob_name"
                    )[:1]
                ),
            )
            .exclude(id=F("latest_id"))
            .filter(
                latest_status__in=ARCHIVABLE_STATUSES,
                latest_verified_at__isnull=False,
            )
            .exclude(latest_blob_name="")
            .filter(
                status__in=ARCHIVABLE_STATUSES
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

        effective_limit = (
            limit if limit is not None else 10
        )

        candidates = list(
            queryset[:effective_limit]
        )

        self.stdout.write(
            f"Mode: {'CLEANUP' if apply_cleanup else 'DRY-RUN'}"
        )

        self.stdout.write(
            f"Candidate superseded references: "
            f"{len(candidates)}"
        )

        references_cleared = 0
        blobs_removed = 0
        blobs_retained = 0
        skipped = 0
        failures = 0

        for candidate in candidates:
            try:
                old_blob_name = candidate.archive_blob_name

                if not re.fullmatch(
                    r"files/[0-9a-f]{64}\.pdf",
                    old_blob_name,
                ):
                    raise RuntimeError(
                        "Invalid original archive reference."
                    )

                self.stdout.write(
                    f"{candidate.id} | {old_blob_name}"
                )

                if not apply_cleanup:
                    continue

                with transaction.atomic():
                    reference_queryset = (
                        LearnerSubmission.objects.filter(
                            archive_blob_name=old_blob_name
                        )
                        .order_by("id")
                    )

                    references = list(
                        reference_queryset.select_for_update(
                            of=("self",),
                            skip_locked=True,
                        )
                    )

                    locked_ids = {
                        ref.id for ref in references
                    }

                    if locked_ids != set(
                        reference_queryset.values_list(
                            "id", flat=True
                        )
                    ):
                        skipped += 1
                        self.stdout.write(
                            "  Blob references are busy. Skipped."
                        )
                        continue

                    current = next(
                        (
                            item
                            for item in references
                            if item.id == candidate.id
                        ),
                        None,
                    )

                    if current is None:
                        skipped += 1
                        continue

                    if current.status not in ARCHIVABLE_STATUSES:
                        skipped += 1
                        continue

                    latest_group = (
                        LearnerSubmission.objects.filter(
                            learner_id=current.learner_id,
                            context__cohort_id=(
                                current.context.cohort_id
                            ),
                            assignment_level__assignment_id=(
                                current.assignment_level.assignment_id
                            ),
                        )
                        .order_by(
                            "-attempt_number",
                            "-submitted_at",
                        )
                    )

                    latest_id = latest_group.values_list(
                        "id", flat=True
                    ).first()

                    if latest_id is None:
                        skipped += 1
                        continue

                    latest = (
                        latest_group.filter(id=latest_id)
                        .select_for_update(
                            of=("self",),
                            skip_locked=True,
                        )
                        .first()
                    )

                    if (
                        latest is None
                        or latest.id == current.id
                        or latest.status not in ARCHIVABLE_STATUSES
                        or not latest.archive_blob_name
                        or not latest.archive_verified_at
                        or latest.context.cohort.end_date is None
                        or latest.context.cohort.end_date > cutoff
                    ):
                        skipped += 1
                        continue

                    if (
                        latest.status
                        == LearnerSubmission.Status.COMPLETED
                        and latest.requires_faculty_approval
                        and not latest.faculty_approved_at
                    ):
                        skipped += 1
                        continue

                    self._verify_replacement(latest)

                    if latest_group.values_list(
                        "id", flat=True
                    ).first() != latest.id:
                        skipped += 1
                        self.stdout.write(
                            "  Latest attempt changed. Skipped."
                        )
                        continue

                    if locked_ids != set(
                        reference_queryset.values_list(
                            "id", flat=True
                        )
                    ):
                        skipped += 1
                        self.stdout.write(
                            "  Blob references changed. Skipped."
                        )
                        continue

                    other_references = (
                        LearnerSubmission.objects.filter(
                            archive_blob_name=old_blob_name
                        )
                        .exclude(id=current.id)
                        .exists()
                    )

                    if other_references:
                        blobs_retained += 1

                        self.stdout.write(
                            "  Blob still referenced. Retained."
                        )

                    else:
                        blob = (
                            get_container_client()
                            .get_blob_client(old_blob_name)
                        )

                        try:
                            props = blob.get_blob_properties()

                            blob.delete_blob(
                                etag=props.etag,
                                match_condition=(
                                    MatchConditions.IfNotModified
                                ),
                            )

                            blobs_removed += 1

                        except ResourceNotFoundError:
                            self.stdout.write(
                                "  Superseded Blob already absent."
                            )

                    current.archive_blob_name = ""
                    current.archive_verified_at = None

                    current.save(
                        update_fields=[
                            "archive_blob_name",
                            "archive_verified_at",
                        ]
                    )

                    references_cleared += 1

            except Exception as exc:
                failures += 1

                self.stderr.write(
                    f"  FAILED: {type(exc).__name__}"
                )

                if isinstance(exc, RuntimeError):
                    self.stderr.write(str(exc))

        self.stdout.write("")
        self.stdout.write(
            f"Obsolete references cleared: {references_cleared}"
        )
        self.stdout.write(
            f"Superseded Blobs removed: {blobs_removed}"
        )
        self.stdout.write(
            f"Shared Blobs retained: {blobs_retained}"
        )
        self.stdout.write(f"Skipped: {skipped}")
        self.stdout.write(f"Failures: {failures}")

        self.stdout.write(
            "Submission history, grading results and "
            "local files were preserved."
        )

        if failures:
            raise CommandError(
                "One or more superseded archives "
                "could not be cleaned."
            )