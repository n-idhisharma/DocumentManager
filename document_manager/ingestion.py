from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
import threading
from typing import Callable, Iterable
import uuid

from azure.core.exceptions import AzureError
import psycopg

from document_manager.search import DocumentSearch, SearchConfig, SearchIntegrationError
from document_manager.storage import (
    BlobDocumentStore,
    BlobNotFoundError,
    StorageError,
    StoredDocument,
)


LOGGER = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
WORKER_POLL_SECONDS = 1
JOB_LEASE_MINUTES = 15


class IngestionIntegrationError(Exception):
    pass


@dataclass(frozen=True)
class IngestionJob:
    job_id: str
    blob_name: str
    file_name: str
    status: str
    attempts: int
    error: str | None
    chunks_indexed: int
    created_at: datetime
    updated_at: datetime


class IngestionQueue:
    def __init__(self, config: SearchConfig):
        self.config = config
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ingestion_jobs (
                        id TEXT PRIMARY KEY,
                        blob_name TEXT NOT NULL,
                        file_name TEXT NOT NULL,
                        status TEXT NOT NULL CHECK (
                            status IN ('queued', 'processing', 'completed', 'failed', 'cancelled')
                        ),
                        attempts INTEGER NOT NULL DEFAULT 0,
                        error TEXT,
                        chunks_indexed INTEGER NOT NULL DEFAULT 0,
                        cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
                        available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        locked_until TIMESTAMPTZ,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        completed_at TIMESTAMPTZ
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS ingestion_jobs_active_blob
                    ON ingestion_jobs (blob_name)
                    WHERE status IN ('queued', 'processing')
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS ingestion_jobs_status_available
                    ON ingestion_jobs (status, available_at, created_at)
                    """
                )
        except psycopg.Error as exc:
            raise IngestionIntegrationError(
                "Unable to initialize the PostgreSQL ingestion queue. "
                "Check PGVECTOR_* settings and ensure the pgvector container is running."
            ) from exc

    def _connect(self):
        return psycopg.connect(
            host=self.config.postgres_host,
            port=self.config.postgres_port,
            dbname=self.config.postgres_database,
            user=self.config.postgres_user,
            password=self.config.postgres_password,
        )

    def enqueue_many(self, documents: Iterable[StoredDocument]) -> tuple[int, int]:
        added = 0
        already_active = 0
        try:
            with self._connect() as connection:
                for document in documents:
                    result = connection.execute(
                        """
                        INSERT INTO ingestion_jobs (id, blob_name, file_name, status)
                        VALUES (%s, %s, %s, 'queued')
                        ON CONFLICT (blob_name)
                            WHERE status IN ('queued', 'processing')
                        DO NOTHING
                        RETURNING id
                        """,
                        (uuid.uuid4().hex, document.blob_name, document.display_name),
                    ).fetchone()
                    if result:
                        added += 1
                    else:
                        already_active += 1
        except psycopg.Error as exc:
            raise IngestionIntegrationError("Unable to enqueue documents for indexing.") from exc
        return added, already_active

    def claim_next(self) -> IngestionJob | None:
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    UPDATE ingestion_jobs
                    SET status = 'failed',
                        error = COALESCE(error, 'Worker lease expired after maximum attempts'),
                        locked_until = NULL,
                        completed_at = now(),
                        updated_at = now()
                    WHERE status = 'processing'
                      AND locked_until < now()
                      AND attempts >= %s
                    """,
                    (MAX_ATTEMPTS,),
                )
                row = connection.execute(
                    """
                    WITH candidate AS (
                        SELECT id
                        FROM ingestion_jobs
                        WHERE (
                            status = 'queued'
                            AND available_at <= now()
                        ) OR (
                            status = 'processing'
                            AND locked_until < now()
                            AND attempts < %s
                        )
                        ORDER BY created_at
                        LIMIT 1
                        FOR UPDATE SKIP LOCKED
                    )
                    UPDATE ingestion_jobs AS job
                    SET status = 'processing',
                        attempts = job.attempts + 1,
                        error = NULL,
                        locked_until = now() + (%s * interval '1 minute'),
                        updated_at = now()
                    FROM candidate
                    WHERE job.id = candidate.id
                    RETURNING job.id, job.blob_name, job.file_name, job.status,
                              job.attempts, job.error, job.chunks_indexed,
                              job.created_at, job.updated_at
                    """,
                    (MAX_ATTEMPTS, JOB_LEASE_MINUTES),
                ).fetchone()
        except psycopg.Error as exc:
            raise IngestionIntegrationError("Unable to claim an ingestion job.") from exc
        return IngestionJob(*row) if row else None

    def complete(self, job_id: str, chunks_indexed: int) -> bool:
        try:
            with self._connect() as connection:
                row = connection.execute(
                    """
                    UPDATE ingestion_jobs
                    SET status = CASE WHEN cancel_requested THEN 'cancelled' ELSE 'completed' END,
                        chunks_indexed = %s,
                        locked_until = NULL,
                        completed_at = now(),
                        updated_at = now()
                    WHERE id = %s AND status = 'processing'
                    RETURNING cancel_requested
                    """,
                    (chunks_indexed, job_id),
                ).fetchone()
        except psycopg.Error as exc:
            raise IngestionIntegrationError("Unable to complete an ingestion job.") from exc
        return bool(row and row[0])

    def fail(self, job_id: str, attempts: int, error: str) -> None:
        retry = attempts < MAX_ATTEMPTS
        retry_delay = min(60, 2 ** max(0, attempts - 1))
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    UPDATE ingestion_jobs
                    SET status = CASE
                            WHEN cancel_requested THEN 'cancelled'
                            WHEN %s THEN 'queued'
                            ELSE 'failed'
                        END,
                        error = %s,
                        available_at = CASE
                            WHEN %s THEN now() + (%s * interval '1 second')
                            ELSE available_at
                        END,
                        locked_until = NULL,
                        completed_at = CASE
                            WHEN cancel_requested THEN now()
                            WHEN %s THEN NULL
                            ELSE now()
                        END,
                        updated_at = now()
                    WHERE id = %s AND status = 'processing'
                    """,
                    (
                        retry,
                        error[:2000],
                        retry,
                        retry_delay,
                        retry,
                        job_id,
                    ),
                )
        except psycopg.Error as exc:
            raise IngestionIntegrationError("Unable to record an ingestion failure.") from exc

    def cancel_for_blob(self, blob_name: str) -> None:
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    UPDATE ingestion_jobs
                    SET status = 'cancelled',
                        completed_at = now(),
                        updated_at = now()
                    WHERE blob_name = %s AND status = 'queued'
                    """,
                    (blob_name,),
                )
                connection.execute(
                    """
                    UPDATE ingestion_jobs
                    SET cancel_requested = TRUE, updated_at = now()
                    WHERE blob_name = %s AND status = 'processing'
                    """,
                    (blob_name,),
                )
        except psycopg.Error as exc:
            raise IngestionIntegrationError("Unable to cancel document ingestion.") from exc

    def retry_failed(self, job_id: str) -> bool:
        try:
            with self._connect() as connection:
                row = connection.execute(
                    """
                    UPDATE ingestion_jobs
                    SET status = 'queued',
                        attempts = 0,
                        error = NULL,
                        available_at = now(),
                        completed_at = NULL,
                        updated_at = now()
                    WHERE id = %s AND status = 'failed'
                      AND NOT EXISTS (
                          SELECT 1
                          FROM ingestion_jobs AS active
                          WHERE active.blob_name = ingestion_jobs.blob_name
                            AND active.status IN ('queued', 'processing')
                      )
                    RETURNING id
                    """,
                    (job_id,),
                ).fetchone()
        except psycopg.Error as exc:
            raise IngestionIntegrationError("Unable to retry the ingestion job.") from exc
        return bool(row)

    def list_recent(self, limit: int = 20) -> list[IngestionJob]:
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    """
                    SELECT id, blob_name, file_name, status, attempts, error,
                           chunks_indexed, created_at, updated_at
                    FROM ingestion_jobs
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (limit,),
                ).fetchall()
        except psycopg.Error as exc:
            raise IngestionIntegrationError("Unable to load ingestion status.") from exc
        return [IngestionJob(*row) for row in rows]


class IngestionWorker:
    def __init__(
        self,
        queue: IngestionQueue,
        store: BlobDocumentStore,
        search_factory: Callable[[], DocumentSearch],
        poll_seconds: float = WORKER_POLL_SECONDS,
    ):
        self.queue = queue
        self._store = store
        self._search_factory = search_factory
        self._poll_seconds = poll_seconds
        self._search: DocumentSearch | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name="document-ingestion-worker",
            daemon=True,
        )

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                job = self.queue.claim_next()
            except IngestionIntegrationError:
                LOGGER.exception("Ingestion worker could not access the queue.")
                self._stop.wait(max(self._poll_seconds, 5))
                continue
            if job is None:
                self._stop.wait(self._poll_seconds)
                continue
            self.process_job(job)

    def process_job(self, job: IngestionJob) -> None:
        try:
            if self._search is None:
                self._search = self._search_factory()
            content = self._store.download(job.blob_name)
            chunks_indexed = self._search.index_document(
                job.blob_name,
                job.file_name,
                content,
            )
            cancelled = self.queue.complete(job.job_id, chunks_indexed)
            if cancelled:
                self._search.delete_document(job.blob_name)
        except (
            ValueError,
            BlobNotFoundError,
            StorageError,
            SearchIntegrationError,
            IngestionIntegrationError,
            AzureError,
            psycopg.Error,
        ) as exc:
            LOGGER.warning("Ingestion failed for %s: %s", job.file_name, exc)
            try:
                self.queue.fail(job.job_id, job.attempts, str(exc))
            except IngestionIntegrationError:
                LOGGER.exception("Unable to record the failure for %s.", job.file_name)

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)
