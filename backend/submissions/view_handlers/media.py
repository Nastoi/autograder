import logging

from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework.views import APIView

from ..blob_archive import download_blob_bytes
from ..models import SubmissionPage


logger = logging.getLogger(__name__)


class PageImageView(APIView):
    """Serve a submission page image from DB or its verified Blob archive."""

    def get(self, request, page_id):
        page = get_object_or_404(
            SubmissionPage,
            id=page_id,
        )

        # Existing behaviour remains first priority.
        if page.image_data:
            return HttpResponse(
                page.image_data,
                content_type=page.image_mime_type,
            )

        if not page.archive_blob_name:
            return HttpResponse(status=404)

        try:
            image_data = download_blob_bytes(
                page.archive_blob_name
            )
        except Exception:
            logger.exception(
                "Unable to read archived page image %s from Blob",
                page.id,
            )
            return HttpResponse(status=404)

        return HttpResponse(
            image_data,
            content_type=page.image_mime_type,
        )
