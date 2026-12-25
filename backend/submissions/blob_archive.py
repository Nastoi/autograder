import hashlib
import os
from io import BytesIO
from tempfile import SpooledTemporaryFile

from azure.core.exceptions import ResourceExistsError
from azure.storage.blob import (
    ContainerClient,
    ContentSettings,
    StandardBlobTier,
)
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from contextlib import contextmanager

from django.db import connection
from django.core.management.base import CommandError

def get_container_client():
    connection_string = settings.AZURE_BLOB_CONNECTION_STRING
    container_name = settings.AZURE_BLOB_CONTAINER_NAME

    if not connection_string or not container_name:
        raise ImproperlyConfigured(
            "Azure Blob archive configuration is incomplete."
        )

    return ContainerClient.from_connection_string(
        conn_str=connection_string,
        container_name=container_name,
    )


def _blob_client(blob_name):
    return get_container_client().get_blob_client(blob_name)


def _sha256_stream(handle):
    digest = hashlib.sha256()

    for chunk in iter(
        lambda: handle.read(1024 * 1024),
        b"",
    ):
        digest.update(chunk)

    return digest.hexdigest()


def _verify_blob(blob, expected_size, expected_sha256):
    props = blob.get_blob_properties()

    if props.size != expected_size:
        raise RuntimeError("Blob size verification failed.")

    digest = hashlib.sha256()

    for chunk in blob.download_blob().chunks():
        digest.update(chunk)

    if digest.hexdigest() != expected_sha256:
        raise RuntimeError("Blob SHA256 verification failed.")

    return props


def _ensure_uploaded(blob_name, handle, size, content_type):
    blob = _blob_client(blob_name)

    expected_sha256 = _sha256_stream(handle)
    handle.seek(0)

    if settings.AZURE_BLOB_ACCESS_TIER.lower() != "cool":
        raise ImproperlyConfigured(
            "Azure Blob archive access tier must be Cool."
        )

    try:
        blob.upload_blob(
            handle,
            overwrite=False,
            length=size,
            standard_blob_tier=StandardBlobTier.COOL,
            content_settings=ContentSettings(
                content_type=content_type,
            ),
        )
    except ResourceExistsError:
        pass

    return _verify_blob(
        blob,
        size,
        expected_sha256,
    )


def ensure_file_uploaded(blob_name, local_path, content_type):
    with open(local_path, "rb") as handle:
        return _ensure_uploaded(
            blob_name,
            handle,
            os.fstat(handle.fileno()).st_size,
            content_type,
        )


def ensure_bytes_uploaded(blob_name, data, content_type):
    with BytesIO(data) as handle:
        return _ensure_uploaded(
            blob_name,
            handle,
            len(data),
            content_type,
        )


def download_blob_bytes(blob_name):
    return _blob_client(blob_name).download_blob().readall()


def download_blob_to_file(blob_name):
    temporary_file = SpooledTemporaryFile(
        max_size=8 * 1024 * 1024,
        mode="w+b",
    )

    try:
        downloader = _blob_client(blob_name).download_blob()

        for chunk in downloader.chunks():
            temporary_file.write(chunk)

        temporary_file.seek(0)
        return temporary_file

    except Exception:
        temporary_file.close()
        raise


@contextmanager
def archive_job_lock():
    lock_id = 61720304

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_try_advisory_lock(%s)",
            [lock_id],
        )
        acquired = cursor.fetchone()[0]

    if not acquired:
        raise CommandError(
            "Another archive or PDF cleanup job is running."
        )

    try:
        yield

    finally:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_unlock(%s)",
                [lock_id],
            )