from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zipfile import BadZipFile

from azure.core.credentials import AzureKeyCredential
from azure.core.exceptions import AzureError
import httpx
import ijson
from azure.search.documents import SearchClient
from azure.search.documents.indexes import SearchIndexClient
from azure.search.documents.indexes.models import (
    HnswAlgorithmConfiguration,
    SearchField,
    SearchFieldDataType,
    SearchIndex,
    SearchableField,
    SemanticConfiguration,
    SemanticField,
    SemanticPrioritizedFields,
    SemanticSearch,
    SimpleField,
    VectorSearch,
    VectorSearchProfile,
)
import psycopg
from fastembed import TextEmbedding
from pgvector import Vector
from pgvector.psycopg import register_vector
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from docx import Document
from docx.opc.exceptions import PackageNotFoundError


EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
EMBEDDING_DIMENSIONS = 384
CHUNK_SIZE = 1200
CHUNK_OVERLAP = 200
SEARCH_API_VERSION = "2026-11-01-preview"
MIN_VECTOR_SIMILARITY = 0.8
SEMANTIC_CONFIGURATION = "document-semantic-config"


class _AsyncResponseReader:
    def __init__(self, chunks: AsyncIterator[bytes]):
        self._chunks = chunks.__aiter__()
        self._buffer = bytearray()
        self._finished = False

    async def read(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        if size < 0:
            while not self._finished:
                try:
                    self._buffer.extend(await self._chunks.__anext__())
                except StopAsyncIteration:
                    self._finished = True
            result = bytes(self._buffer)
            self._buffer.clear()
            return result
        if not self._buffer and not self._finished:
            try:
                self._buffer.extend(await self._chunks.__anext__())
            except StopAsyncIteration:
                self._finished = True
        result = bytes(self._buffer[:size])
        del self._buffer[:size]
        return result


class SearchIntegrationError(Exception):
    pass


@dataclass(frozen=True)
class SearchConfig:
    endpoint: str
    admin_key: str
    index_name: str
    postgres_host: str
    postgres_port: int
    postgres_database: str
    postgres_user: str
    postgres_password: str

    @classmethod
    def from_environment(cls) -> "SearchConfig":
        values = {
            "AZURE_SEARCH_ENDPOINT": os.getenv("AZURE_SEARCH_ENDPOINT", "").strip(),
            "AZURE_SEARCH_ADMIN_KEY": os.getenv("AZURE_SEARCH_ADMIN_KEY", "").strip(),
            "AZURE_SEARCH_INDEX": os.getenv("AZURE_SEARCH_INDEX", "document-chunks").strip(),
            "PGVECTOR_PASSWORD": os.getenv("PGVECTOR_PASSWORD", "").strip(),
        }
        missing = [key for key, value in values.items() if not value]
        if missing:
            raise ValueError(
                "Configure " + ", ".join(missing) + " in document_manager/.env."
            )
        try:
            postgres_port = int(os.getenv("PGVECTOR_PORT", "54329"))
        except ValueError as exc:
            raise ValueError("PGVECTOR_PORT must be an integer.") from exc
        if not 1 <= postgres_port <= 65535:
            raise ValueError("PGVECTOR_PORT must be between 1 and 65535.")
        return cls(**{
            "endpoint": values["AZURE_SEARCH_ENDPOINT"],
            "admin_key": values["AZURE_SEARCH_ADMIN_KEY"],
            "index_name": values["AZURE_SEARCH_INDEX"],
            "postgres_host": os.getenv("PGVECTOR_HOST", "127.0.0.1").strip(),
            "postgres_port": postgres_port,
            "postgres_database": os.getenv("PGVECTOR_DATABASE", "documentmanager").strip(),
            "postgres_user": os.getenv("PGVECTOR_USER", "documentmanager").strip(),
            "postgres_password": values["PGVECTOR_PASSWORD"],
        })


def extract_text(filename: str, content: bytes) -> str:
    extension = Path(filename).suffix.lower()
    if extension == ".pdf":
        text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(content)).pages)
    elif extension == ".docx":
        document = Document(BytesIO(content))
        parts = [paragraph.text for paragraph in document.paragraphs]
        parts.extend(
            cell.text
            for table in document.tables
            for row in table.rows
            for cell in row.cells
        )
        text = "\n".join(parts)
    elif extension == ".doc":
        antiword = shutil.which("antiword")
        if not antiword:
            raise ValueError(
                "Legacy DOC extraction requires antiword. Install antiword or convert "
                "the file to DOCX, then retry indexing."
            )
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "document.doc"
            source.write_bytes(content)
            result = subprocess.run(
                [antiword, str(source)],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        text = result.stdout
    else:
        raise ValueError("Only PDF, DOC, and DOCX files can be indexed.")

    normalized = re.sub(r"[ \t]+", " ", text)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized).strip()
    if not normalized:
        raise ValueError("No searchable text could be extracted from this document.")
    return normalized


def chunk_text(text: str, chunk_size: int = CHUNK_SIZE,
               overlap: int = CHUNK_OVERLAP) -> list[str]:
    if chunk_size < 1 or overlap < 0 or overlap >= chunk_size:
        raise ValueError("Chunk overlap must be non-negative and smaller than chunk size.")
    normalized = re.sub(r"\s+", " ", text).strip()
    chunks = []
    start = 0
    while start < len(normalized):
        end = min(start + chunk_size, len(normalized))
        if end < len(normalized):
            boundary = normalized.rfind(" ", start + chunk_size // 2, end)
            if boundary > start:
                end = boundary
        chunk = normalized[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end == len(normalized):
            break
        start = max(end - overlap, start + 1)
    return chunks


class DocumentSearch:
    def __init__(self, config: SearchConfig, embedding_model: TextEmbedding | None = None):
        self.config = config
        credential = AzureKeyCredential(config.admin_key)
        self._index_client = SearchIndexClient(config.endpoint, credential)
        self._search_client = SearchClient(
            config.endpoint, config.index_name, credential
        )
        try:
            self._ensure_index()
        except AzureError as exc:
            raise SearchIntegrationError(
                "Unable to initialize the Azure AI Search index. Check the service "
                "endpoint and admin key."
            ) from exc
        self._ensure_database()
        try:
            self._embedder = embedding_model or TextEmbedding(model_name=EMBEDDING_MODEL)
        except (OSError, RuntimeError, ValueError) as exc:
            raise SearchIntegrationError(
                "Unable to initialize the local embedding model. Check internet "
                "access and try again."
            ) from exc

    def _ensure_index(self) -> None:
        fields = [
            SimpleField(
                name="id",
                type=SearchFieldDataType.String,
                key=True,
                filterable=True,
            ),
            SimpleField(name="blob_name", type=SearchFieldDataType.String, filterable=True),
            SearchableField(name="file_name", type=SearchFieldDataType.String),
            SimpleField(name="chunk_index", type=SearchFieldDataType.Int32),
            SearchableField(name="content", type=SearchFieldDataType.String),
            SearchField(
                name="content_vector",
                type=SearchFieldDataType.Collection(SearchFieldDataType.Single),
                searchable=True,
                vector_search_dimensions=EMBEDDING_DIMENSIONS,
                vector_search_profile_name="document-vector-profile",
            ),
        ]
        vector_search = VectorSearch(
            algorithms=[HnswAlgorithmConfiguration(name="document-hnsw")],
            profiles=[
                VectorSearchProfile(
                    name="document-vector-profile",
                    algorithm_configuration_name="document-hnsw",
                )
            ],
        )
        semantic_search = SemanticSearch(
            configurations=[
                SemanticConfiguration(
                    name=SEMANTIC_CONFIGURATION,
                    prioritized_fields=SemanticPrioritizedFields(
                        title_field=SemanticField(field_name="file_name"),
                        content_fields=[SemanticField(field_name="content")],
                    ),
                )
            ],
            default_configuration_name=SEMANTIC_CONFIGURATION,
        )
        self._index_client.create_or_update_index(
            SearchIndex(
                name=self.config.index_name,
                fields=fields,
                vector_search=vector_search,
                semantic_search=semantic_search,
            )
        )

    def _connect(self):
        connection = psycopg.connect(
            host=self.config.postgres_host,
            port=self.config.postgres_port,
            dbname=self.config.postgres_database,
            user=self.config.postgres_user,
            password=self.config.postgres_password,
        )
        register_vector(connection)
        return connection

    def _ensure_database(self) -> None:
        try:
            with psycopg.connect(
                host=self.config.postgres_host,
                port=self.config.postgres_port,
                dbname=self.config.postgres_database,
                user=self.config.postgres_user,
                password=self.config.postgres_password,
            ) as connection:
                connection.execute("CREATE EXTENSION IF NOT EXISTS vector")
                register_vector(connection)
                connection.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS document_chunks (
                        id TEXT PRIMARY KEY,
                        blob_name TEXT NOT NULL,
                        file_name TEXT NOT NULL,
                        chunk_index INTEGER NOT NULL,
                        content TEXT NOT NULL,
                        embedding vector({EMBEDDING_DIMENSIONS}) NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                    """
                )
        except psycopg.Error as exc:
            raise SearchIntegrationError(
                "Unable to initialize pgvector. Check PGVECTOR_* settings and ensure the "
                "pgvector container is running."
            ) from exc

    def index_document(self, blob_name: str, file_name: str, content: bytes) -> int:
        try:
            chunks = chunk_text(extract_text(file_name, content))
        except (PdfReadError, PackageNotFoundError, BadZipFile, OSError,
                subprocess.SubprocessError) as exc:
            raise ValueError("The document could not be read for indexing.") from exc
        try:
            vectors = [vector.tolist() for vector in self._embedder.embed(chunks)]
        except (OSError, RuntimeError, ValueError) as exc:
            raise SearchIntegrationError("The local embedding model failed.") from exc
        if len(vectors) != len(chunks) or any(
            len(vector) != EMBEDDING_DIMENSIONS for vector in vectors
        ):
            raise SearchIntegrationError("The embedding model returned invalid vectors.")
        documents = [
            {
                "id": sha256(f"{blob_name}:{index}".encode("utf-8")).hexdigest(),
                "blob_name": blob_name,
                "file_name": file_name,
                "chunk_index": index,
                "content": chunk,
                "content_vector": vector,
            }
            for index, (chunk, vector) in enumerate(zip(chunks, vectors))
        ]
        try:
            with self._connect() as connection:
                previous = connection.execute(
                    "SELECT id FROM document_chunks WHERE blob_name = %s",
                    (blob_name,),
                ).fetchall()
                with connection.cursor() as cursor:
                    cursor.executemany(
                        """
                        INSERT INTO document_chunks
                            (id, blob_name, file_name, chunk_index, content, embedding, updated_at)
                        VALUES (%s, %s, %s, %s, %s, %s, now())
                        ON CONFLICT (id) DO UPDATE SET
                            file_name = EXCLUDED.file_name,
                            content = EXCLUDED.content,
                            embedding = EXCLUDED.embedding,
                            updated_at = now()
                        """,
                        [
                            (
                                document["id"],
                                blob_name,
                                file_name,
                                document["chunk_index"],
                                document["content"],
                                Vector(document["content_vector"]),
                            )
                            for document in documents
                        ],
                    )
        except (psycopg.Error, AzureError) as exc:
            raise SearchIntegrationError("Unable to store document vectors in pgvector.") from exc

        try:
            for batch_start in range(0, len(documents), 500):
                batch = documents[batch_start:batch_start + 500]
                results = self._search_client.upload_documents(documents=batch)
                failed = [result.key for result in results if not result.succeeded]
                if failed:
                    raise SearchIntegrationError(
                        f"Azure AI Search rejected {len(failed)} document chunks."
                    )
            current_ids = {document["id"] for document in documents}
            stale_ids = [row[0] for row in previous if row[0] not in current_ids]
            self._delete_search_ids(stale_ids)
            if stale_ids:
                with self._connect() as connection:
                    connection.execute(
                        "DELETE FROM document_chunks WHERE id = ANY(%s)",
                        (stale_ids,),
                    )
        except (psycopg.Error, AzureError) as exc:
            raise SearchIntegrationError("Unable to remove stale pgvector chunks.") from exc
        return len(documents)

    def search(self, query: str, limit: int = 3) -> list[dict]:
        if not query.strip():
            return []
        request = self._build_search_request(query, self._embed_query(query))
        try:
            with urlopen(request, timeout=30) as response:
                payload = json.loads(response.read())
        except HTTPError as exc:
            raise SearchIntegrationError(
                f"Azure AI Search hybrid query failed (HTTP {exc.code})."
            ) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise SearchIntegrationError(
                "Unable to connect to Azure AI Search for the hybrid query."
            ) from exc
        except json.JSONDecodeError as exc:
            raise SearchIntegrationError(
                "Azure AI Search returned an invalid hybrid-search response."
            ) from exc

        if not isinstance(payload, dict) or not isinstance(payload.get("value"), list):
            raise SearchIntegrationError(
                "Azure AI Search returned an invalid hybrid-search response."
            )
        return [self._format_search_result(result) for result in payload["value"][:limit]]

    async def search_stream(
        self,
        query: str,
        limit: int = 3,
    ) -> AsyncIterator[dict]:
        if not query.strip() or limit <= 0:
            return
        query_vector = await asyncio.to_thread(self._embed_query, query)
        request = self._build_search_request(query, query_vector)
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                async with client.stream(
                    "POST",
                    request.full_url,
                    content=request.data,
                    headers=dict(request.header_items()),
                ) as response:
                    if response.status_code >= 400:
                        raise SearchIntegrationError(
                            "Azure AI Search hybrid query failed "
                            f"(HTTP {response.status_code})."
                        )
                    reader = _AsyncResponseReader(response.aiter_bytes())
                    count = 0
                    async for result in ijson.items_async(reader, "value.item"):
                        yield self._format_search_result(result)
                        count += 1
                        if count >= limit:
                            break
        except httpx.TimeoutException as exc:
            raise SearchIntegrationError(
                "Azure AI Search hybrid query timed out."
            ) from exc
        except httpx.TransportError as exc:
            raise SearchIntegrationError(
                "Unable to connect to Azure AI Search for the hybrid query."
            ) from exc
        except ijson.common.JSONError as exc:
            raise SearchIntegrationError(
                "Azure AI Search returned an invalid hybrid-search response."
            ) from exc

    def _embed_query(self, query: str) -> list[float]:
        try:
            return next(self._embedder.query_embed(query)).tolist()
        except (OSError, RuntimeError, ValueError) as exc:
            raise SearchIntegrationError("The local embedding model failed.") from exc

    def _build_search_request(self, query: str, query_vector: list[float]) -> Request:
        request_body = {
            "search": query,
            "searchMode": "all",
            "vectorQueries": [
                {
                    "kind": "vector",
                    "vector": query_vector,
                    "k": 50,
                    "fields": "content_vector",
                    "threshold": {
                        "kind": "vectorSimilarity",
                        "value": MIN_VECTOR_SIMILARITY,
                    },
                }
            ],
            "queryType": "semantic",
            "semanticConfiguration": SEMANTIC_CONFIGURATION,
            "select": "file_name,blob_name,chunk_index,content",
            "top": 50,
        }
        return Request(
            (
                f"{self.config.endpoint.rstrip('/')}/indexes/"
                f"{self.config.index_name}/docs/search"
                f"?api-version={SEARCH_API_VERSION}"
            ),
            data=json.dumps(request_body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "api-key": self.config.admin_key,
            },
            method="POST",
        )

    @staticmethod
    def _format_search_result(result: dict) -> dict:
        try:
            score = result.get("@search.score", 0)
            reranker_score = result.get("@search.rerankerScore")
            return {
                "file_name": result["file_name"],
                "blob_name": result["blob_name"],
                "content": result["content"],
                "score": float(score),
                "reranker_score": (
                    float(reranker_score) if reranker_score is not None else None
                ),
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise SearchIntegrationError(
                "Azure AI Search returned an incomplete hybrid-search result."
            ) from exc

    def delete_document(self, blob_name: str) -> None:
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT id FROM document_chunks WHERE blob_name = %s",
                    (blob_name,),
                ).fetchall()
                ids = [row[0] for row in rows]
            if ids:
                self._delete_search_ids(ids)
                with self._connect() as connection:
                    connection.execute(
                        "DELETE FROM document_chunks WHERE blob_name = %s",
                        (blob_name,),
                    )
        except psycopg.Error as exc:
            raise SearchIntegrationError("Unable to remove document vectors.") from exc

    def _delete_search_ids(self, document_ids: list[str]) -> None:
        for batch_start in range(0, len(document_ids), 500):
            batch = document_ids[batch_start:batch_start + 500]
            results = self._search_client.delete_documents(
                documents=[{"id": document_id} for document_id in batch]
            )
            if any(not result.succeeded for result in results):
                raise SearchIntegrationError("Azure AI Search could not delete stale chunks.")
