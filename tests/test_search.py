import asyncio
from io import BytesIO
import json
from types import SimpleNamespace

from docx import Document
import pytest

import document_manager.search as search_module
from document_manager.search import (
    DocumentSearch,
    MIN_VECTOR_SIMILARITY,
    SEARCH_API_VERSION,
    SEMANTIC_CONFIGURATION,
    chunk_text,
    extract_text,
)


def test_chunk_text_preserves_terms_across_boundaries():
    text = "alpha beta gamma delta epsilon zeta eta theta"

    chunks = chunk_text(text, chunk_size=18, overlap=5)

    assert len(chunks) > 1
    assert " ".join(chunks).replace("  ", " ").startswith("alpha beta gamma")
    assert all(len(chunk) <= 18 for chunk in chunks)


def test_extract_docx_includes_paragraphs_and_table_cells():
    document = Document()
    document.add_paragraph("Important contract paragraph.")
    table = document.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "Table information."
    stream = BytesIO()
    document.save(stream)

    text = extract_text("contract.docx", stream.getvalue())

    assert "Important contract paragraph." in text
    assert "Table information." in text


def test_extract_rejects_unsupported_document_type():
    with pytest.raises(ValueError, match="Only PDF, DOC"):
        extract_text("image.png", b"data")


def test_search_sends_thresholded_hybrid_query(monkeypatch):
    class FakeVector:
        def tolist(self):
            return [0.25] * 384

    class FakeEmbedder:
        def query_embed(self, query):
            assert query == "invoice terms"
            return iter([FakeVector()])

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return json.dumps({
                "value": [
                    {
                        "file_name": f"invoice-{index}.pdf",
                        "blob_name": f"blob-{index}.pdf",
                        "content": f"Payment detail {index}.",
                        "@search.score": 1.0,
                        "@search.rerankerScore": 2.4,
                    }
                    for index in range(4)
                ]
            }).encode("utf-8")

    def fake_urlopen(request, timeout):
        body = json.loads(request.data)
        assert request.full_url.endswith(
            f"/indexes/documents/docs/search?api-version={SEARCH_API_VERSION}"
        )
        assert timeout == 30
        assert body["search"] == "invoice terms"
        assert body["searchMode"] == "all"
        assert body["queryType"] == "semantic"
        assert body["semanticConfiguration"] == SEMANTIC_CONFIGURATION
        assert body["vectorQueries"][0]["k"] == 50
        assert body["top"] == 50
        assert body["vectorQueries"][0]["threshold"] == {
            "kind": "vectorSimilarity",
            "value": MIN_VECTOR_SIMILARITY,
        }
        return FakeResponse()

    monkeypatch.setattr(search_module, "urlopen", fake_urlopen)

    service = DocumentSearch.__new__(DocumentSearch)
    service.config = SimpleNamespace(
        endpoint="https://search.example.net",
        index_name="documents",
        admin_key="test-key",
    )
    service._embedder = FakeEmbedder()

    results = service.search("invoice terms")

    assert results[0]["file_name"] == "invoice-0.pdf"
    assert len(results) == 3
    assert results[0]["reranker_score"] == 2.4


def test_search_stream_yields_ranked_results_before_response_finishes(monkeypatch):
    class FakeVector:
        def tolist(self):
            return [0.25] * 384

    class FakeEmbedder:
        def query_embed(self, query):
            assert query == "invoice terms"
            return iter([FakeVector()])

    first_result = {
        "file_name": "invoice.pdf",
        "blob_name": "invoice",
        "content": "Payment terms.",
        "@search.score": 1.0,
        "@search.rerankerScore": 2.4,
    }
    second_result = {
        "file_name": "large.pdf",
        "blob_name": "large",
        "content": "later result " * 12000,
        "@search.score": 0.9,
    }
    response_body = json.dumps({"value": [first_result, second_result]}).encode()

    class FakeResponse:
        status_code = 200

        def __init__(self):
            self.bytes_yielded = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def aiter_bytes(self):
            for start in range(0, len(response_body), 8192):
                chunk = response_body[start:start + 8192]
                self.bytes_yielded += len(chunk)
                yield chunk

    response = FakeResponse()

    class FakeClient:
        def __init__(self, timeout):
            assert timeout == 30

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        def stream(self, method, url, content, headers):
            assert method == "POST"
            assert url.endswith(
                f"/indexes/documents/docs/search?api-version={SEARCH_API_VERSION}"
            )
            body = json.loads(content)
            assert body["search"] == "invoice terms"
            assert body["vectorQueries"][0]["threshold"]["value"] == MIN_VECTOR_SIMILARITY
            assert any(name.lower() == "api-key" for name in headers)
            assert any(name.lower() == "content-type" for name in headers)
            return response

    monkeypatch.setattr(search_module.httpx, "AsyncClient", FakeClient)
    service = DocumentSearch.__new__(DocumentSearch)
    service.config = SimpleNamespace(
        endpoint="https://search.example.net",
        index_name="documents",
        admin_key="test-key",
    )
    service._embedder = FakeEmbedder()

    async def get_first_result():
        results = service.search_stream("invoice terms", limit=1)
        try:
            return await anext(results)
        finally:
            await results.aclose()

    result = asyncio.run(get_first_result())

    assert result["file_name"] == "invoice.pdf"
    assert result["reranker_score"] == 2.4
    assert response.bytes_yielded < len(response_body)


def test_search_index_defines_vector_and_text_fields():
    class FakeIndexClient:
        def create_or_update_index(self, index):
            self.index = index

    service = DocumentSearch.__new__(DocumentSearch)
    service.config = type("Config", (), {"index_name": "documents"})()
    service._index_client = FakeIndexClient()

    service._ensure_index()

    fields = {field.name: field for field in service._index_client.index.fields}
    assert fields["content"].searchable
    assert fields["content_vector"].vector_search_dimensions == 384
    assert service._index_client.index.vector_search.profiles[0].name == "document-vector-profile"
    assert (
        service._index_client.index.semantic_search.default_configuration_name
        == SEMANTIC_CONFIGURATION
    )
