from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from azure.storage.blob import ContentSettings

from document_manager.storage import (
    BlobDocumentStore,
    BlobNotFoundError,
    StorageConfig,
    StorageError,
    sanitize_display_name,
    validate_upload,
)


PDF = b"%PDF-1.7 test"
DOCX = b"PK test"
DOC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1test"


def test_sanitize_display_name_replaces_untrusted_characters():
    assert sanitize_display_name("../../Quarterly report.pdf") == "Quarterly report.pdf"
    assert sanitize_display_name("bad?name.docx") == "bad_name.docx"


@pytest.mark.parametrize(
    ("filename", "content", "declared_type"),
    [
        ("report.pdf", PDF, "application/pdf"),
        ("brief.doc", DOC, "application/msword"),
        ("proposal.docx", DOCX, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ],
)
def test_validate_supported_uploads(filename, content, declared_type):
    display_name, extension = validate_upload(filename, content, declared_type, 1024)
    assert display_name == filename
    assert extension == "." + filename.rsplit(".", 1)[1]


def test_validate_rejects_unsupported_extension():
    with pytest.raises(ValueError, match="Only PDF"):
        validate_upload("script.exe", b"data", "application/octet-stream")


def test_validate_rejects_invalid_signature():
    with pytest.raises(ValueError, match="PDF"):
        validate_upload("report.pdf", b"not a pdf", "application/pdf")


class MockBlobClient:
    def __init__(self):
        self.upload_args = None
        self.properties = None
        self.content = b""

    def upload_blob(self, content, **kwargs):
        self.upload_args = (content, kwargs)
        self.content = content

    def get_blob_properties(self):
        return SimpleNamespace(last_modified=datetime(2026, 1, 1, tzinfo=timezone.utc))

    def download_blob(self):
        return SimpleNamespace(readall=lambda: self.content)


class MockContainerClient:
    def __init__(self):
        self.blob = MockBlobClient()
        self.deleted = []
        self.items = []

    def get_blob_client(self, name):
        self.blob_name = name
        return self.blob

    def list_blobs(self, include=None):
        return iter(self.items)

    def delete_blob(self, name):
        self.deleted.append(name)


class MockServiceClient:
    def __init__(self, container):
        self.container = container

    def get_container_client(self, name):
        assert name == "documents"
        return self.container


@pytest.fixture
def mock_store():
    container = MockContainerClient()
    service = MockServiceClient(container)
    config = StorageConfig("https://example.blob.core.windows.net", "documents", 25)
    store = BlobDocumentStore(config, credential=object(), service_client=service)
    return store, container


def test_upload_generates_identifier_and_metadata(mock_store):
    store, container = mock_store
    document = store.upload("Quarterly report.pdf", PDF, "application/pdf")

    assert container.blob_name.endswith(".pdf")
    assert len(container.blob_name) == 36
    assert container.blob.upload_args[0] == PDF
    assert container.blob.upload_args[1]["metadata"]["display_name"] == "Quarterly report.pdf"
    content_settings = container.blob.upload_args[1]["content_settings"]
    assert isinstance(content_settings, ContentSettings)
    assert content_settings.content_type == "application/pdf"
    assert document.display_name == "Quarterly report.pdf"


def test_list_returns_documents(mock_store):
    store, container = mock_store
    container.items = [
        SimpleNamespace(
            name="abc.pdf",
            metadata={"display_name": "report.pdf"},
            size=42,
            content_settings=SimpleNamespace(content_type="application/pdf"),
            last_modified=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
    ]
    documents = store.list_documents()
    assert len(documents) == 1
    assert documents[0].display_name == "report.pdf"
    assert documents[0].size == 42


def test_list_excludes_non_document_blobs(mock_store):
    store, container = mock_store
    container.items = [
        SimpleNamespace(name="image.png", metadata={}, size=42),
        SimpleNamespace(name="report.pdf", metadata={}, size=42),
    ]

    documents = store.list_documents()

    assert [document.blob_name for document in documents] == ["report.pdf"]


def test_download_reads_blob_content(mock_store):
    store, container = mock_store
    container.blob.content = PDF

    assert store.download("abc.pdf") == PDF


def test_delete_calls_container(mock_store):
    store, container = mock_store
    store.delete("abc.pdf")
    assert container.deleted == ["abc.pdf"]


def test_delete_rejects_blob_path(mock_store):
    store, _ = mock_store
    with pytest.raises(ValueError):
        store.delete("../abc.pdf")
