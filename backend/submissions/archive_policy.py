from django.db.models import Q

from submissions.models import LearnerSubmission


NON_COMPLETED_ARCHIVE_STATUSES = (
    LearnerSubmission.Status.ERROR,
    LearnerSubmission.Status.CANCELLED,
)

ARCHIVABLE_STATUSES = (
    LearnerSubmission.Status.COMPLETED,
    *NON_COMPLETED_ARCHIVE_STATUSES,
)


def local_purge_eligibility(cutoff):
    """
    Completed submissions retain the existing completion and approval
    safeguards.

    Error and cancelled submissions may not have completed_at.
    For those submissions, use the verified archive timestamp instead.
    """

    completed = (
        Q(status=LearnerSubmission.Status.COMPLETED)
        & (
            Q(completed_at__lte=cutoff)
            | Q(
                completed_at__isnull=True,
                archive_verified_at__lte=cutoff,
            )
        )
        & (
            Q(requires_faculty_approval=False)
            | Q(faculty_approved_at__isnull=False)
        )
    )

    other_settled = Q(
        status__in=NON_COMPLETED_ARCHIVE_STATUSES,
        archive_verified_at__lte=cutoff,
    )

    return completed | other_settled