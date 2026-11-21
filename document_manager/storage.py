from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Protocol
import os
import re
import uuid

from azure.core.exceptions import AzureError, ResourceNotFoundError
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient, ContentSettings


ALLOWED_EXTENSIONS = {".pdf", ".doc", ".docx"}
CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


class BlobNotFoundError(Exception):
    pass


class StorageError(Exception):
    pass


class UploadLike(Protocol):
    name: str
    type: str

    def getvalue(self) -> bytes:
        ...


@dataclass(frozen=True)
class StoredDocument:
    blob_name: str
    display_name: str
    size: int
    content_type: str
    last_modified: datetime | None


@dataclass(frozen=True)
class StorageConfig:
    account_url: str
    container_name: str
    max_upload_size_mb: int = 25

    @classmethod
    def from_environment(cls) -> "StorageConfig":
        account_url = os.getenv("AZURE_STORAGE_ACCOUNT_URL", "").strip()
        container_name = os.getenv("AZURE_STORAGE_CONTAINER", "").strip()
        if not account_url or not container_name:
            raise ValueError(
                "AZURE_STORAGE_ACCOUNT_URL and AZURE_STORAGE_CONTAINER must be configured."
            )

        try:
            max_upload_size_mb = int(os.getenv("MAX_UPLOAD_SIZE_MB", "25"))
        except ValueError as exc:
            raise ValueError("MAX_UPLOAD_SIZE_MB must be an integer.") from exc
        if max_upload_size_mb < 1:
            raise ValueError("MAX_UPLOAD_SIZE_MB must be greater than zero.")
        return cls(account_url, container_name, max_upload_size_mb)


def sanitize_display_name(filename: str) -> str:
    name = Path(filename or "document").name
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name or "document"


def validate_upload(filename: str, content: bytes, declared_type: str = "",
                    max_size_bytes: int = 25 * 1024 * 1024) -> tuple[str, str]:
    display_name = sanitize_display_name(filename)
    extension = Path(display_name).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise ValueError("Only PDF, DOC, and DOCX files are supported.")
    if not content:
        raise ValueError("The selected file is empty.")
    if len(content) > max_size_bytes:
        raise ValueError("The selected file exceeds the configured upload size limit.")

    if declared_type and declared_type not in {"application/octet-stream", "binary/octet-stream"}:
        accepted = {CONTENT_TYPES[extension], "application/zip"}
        if declared_type not in accepted:
            raise ValueError("The file type does not match its extension.")

    if extension == ".pdf" and not content.startswith(b"%PDF-"):
        raise ValueError("The PDF file signature is invalid.")
    if extension == ".doc" and not content.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise ValueError("The DOC file signature is invalid.")
    if extension == ".docx" and not content.startswith(b"PK"):
        raise ValueError("The DOCX file signature is invalid.")
    return display_name, extension


class BlobDocumentStore:
    def __init__(self, config: StorageConfig,
                 credential=None,
                 service_client=None):
        self.config = config
        self._credential = credential or DefaultAzureCredential()
        self._service = service_client or BlobServiceClient(
            account_url=config.account_url,
            credential=self._credential,
        )
        self._container = self._service.get_container_client(config.container_name)

    def upload(self, filename: str, content: bytes, declared_type: str = "") -> StoredDocument:
        display_name, extension = validate_upload(
            filename,
            content,
            declared_type,
            self.config.max_upload_size_mb * 1024 * 1024,
        )
        blob_name = f"{uuid.uuid4().hex}{extension}"
        try:
            blob = self._container.get_blob_client(blob_name)
            blob.upload_blob(
                content,
                overwrite=False,
                content_settings=ContentSettings(content_type=CONTENT_TYPES[extension]),
                metadata={"display_name": display_name},
            )
            properties = blob.get_blob_properties()
            return StoredDocument(
                blob_name=blob_name,
                display_name=display_name,
                size=len(content),
                content_type=CONTENT_TYPES[extension],
                last_modified=properties.last_modified,
            )
        except AzureError as exc:
            raise StorageError("Unable to upload the document.") from exc

    def list_documents(self) -> list[StoredDocument]:
        try:
            items: Iterable = self._container.list_blobs(include=["metadata"])
            documents = []
            for item in items:
                extension = Path(item.name).suffix.lower()
                if extension not in ALLOWED_EXTENSIONS:
                    continue
                display_name = getattr(item, "metadata", {}).get("display_name")
                if not display_name:
                    display_name = sanitize_display_name(item.name)
                size = getattr(item, "size", 0) or 0
                content_settings = getattr(item, "content_settings", None)
                content_type = (
                    getattr(content_settings, "content_type", "")
                    if content_settings else ""
                )
                documents.append(StoredDocument(
                    blob_name=item.name,
                    display_name=display_name,
                    size=size,
                    content_type=content_type,
                    last_modified=getattr(item, "last_modified", None),
                ))
            return sorted(
                documents,
                key=lambda doc: doc.last_modified.timestamp() if doc.last_modified else 0,
                reverse=True,
            )
        except AzureError as exc:
            raise StorageError("Unable to list documents.") from exc

    def download(self, blob_name: str) -> bytes:
        if not blob_name or "/" in blob_name or "\\" in blob_name:
            raise ValueError("Invalid document identifier.")
        try:
            return self._container.get_blob_client(blob_name).download_blob().readall()
        except ResourceNotFoundError as exc:
            raise BlobNotFoundError("The document no longer exists.") from exc
        except AzureError as exc:
            raise StorageError("Unable to download the document.") from exc

    def delete(self, blob_name: str) -> None:
        if not blob_name or "/" in blob_name or "\\" in blob_name:
            raise ValueError("Invalid document identifier.")
        try:
            self._container.delete_blob(blob_name)
        except ResourceNotFoundError as exc:
            raise BlobNotFoundError("The document no longer exists.") from exc
        except AzureError as exc:
            raise StorageError("Unable to delete the document.") from exc
