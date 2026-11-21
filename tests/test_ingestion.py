from datetime import datetime, timezone

from document_manager.ingestion import IngestionJob, IngestionWorker
from document_manager.storage import StorageError


def make_job(attempts=1):
    now = datetime.now(timezone.utc)
    return IngestionJob(
        job_id="job-1",
        blob_name="document.pdf",
        file_name="document.pdf",
        status="processing",
        attempts=attempts,
        error=None,
        chunks_indexed=0,
        created_at=now,
        updated_at=now,
    )


class FakeQueue:
    def __init__(self, cancelled=False):
        self.cancelled = cancelled
        self.completed = None
        self.failure = None

    def complete(self, job_id, chunks_indexed):
        self.completed = (job_id, chunks_indexed)
        return self.cancelled

    def fail(self, job_id, attempts, error):
        self.failure = (job_id, attempts, error)


class FakeStore:
    def __init__(self, content=b"document contents"):
        self.content = content

    def download(self, blob_name):
        return self.content


class FakeSearch:
    def __init__(self, chunks=4):
        self.chunks = chunks
        self.indexed = None
        self.deleted = []

    def index_document(self, blob_name, file_name, content):
        self.indexed = (blob_name, file_name, content)
        return self.chunks

    def delete_document(self, blob_name):
        self.deleted.append(blob_name)


def test_worker_completes_indexing_job_and_records_chunk_count():
    queue = FakeQueue()
    store = FakeStore()
    search = FakeSearch()
    worker = IngestionWorker(queue, store, lambda: search)

    worker.process_job(make_job())

    assert search.indexed == ("document.pdf", "document.pdf", b"document contents")
    assert queue.completed == ("job-1", 4)
    assert queue.failure is None


def test_worker_cleans_up_index_when_document_was_deleted_mid_ingestion():
    queue = FakeQueue(cancelled=True)
    search = FakeSearch()
    worker = IngestionWorker(queue, FakeStore(), lambda: search)

    worker.process_job(make_job())

    assert queue.completed == ("job-1", 4)
    assert search.deleted == ["document.pdf"]


def test_worker_records_storage_failures_for_retry():
    class MissingStore:
        def download(self, blob_name):
            raise StorageError("Blob download failed.")

    queue = FakeQueue()
    worker = IngestionWorker(queue, MissingStore(), lambda: FakeSearch())

    worker.process_job(make_job(attempts=2))

    assert queue.failure == ("job-1", 2, "Blob download failed.")
    assert queue.completed is None
