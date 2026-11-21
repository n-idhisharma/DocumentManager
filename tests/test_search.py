from io import BytesIO

from docx import Document
import pytest

from document_manager.search import DocumentSearch, chunk_text, extract_text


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


def test_search_sends_keyword_and_vector_queries():
    class FakeVector:
        def tolist(self):
            return [0.25] * 384

    class FakeEmbedder:
        def query_embed(self, query):
            assert query == "invoice terms"
            return iter([FakeVector()])

    class FakeSearchClient:
        def search(self, **kwargs):
            self.kwargs = kwargs
            return iter([{
                "file_name": "invoice.pdf",
                "blob_name": "blob-id.pdf",
                "content": "Payment is due in 30 days.",
                "@search.score": 1.0,
            }])

    service = DocumentSearch.__new__(DocumentSearch)
    service._embedder = FakeEmbedder()
    service._search_client = FakeSearchClient()

    results = service.search("invoice terms")

    assert service._search_client.kwargs["search_text"] == "invoice terms"
    assert service._search_client.kwargs["vector_queries"][0].fields == "content_vector"
    assert results[0]["file_name"] == "invoice.pdf"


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
