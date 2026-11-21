from collections.abc import AsyncIterator
import os
from pathlib import Path

import streamlit as st
from azure.core.exceptions import AzureError
from dotenv import load_dotenv
import psycopg

from document_manager.storage import (
    BlobDocumentStore,
    BlobNotFoundError,
    StorageConfig,
    StorageError,
)
from document_manager.search import (
    DocumentSearch,
    SearchConfig,
    SearchIntegrationError,
)
from document_manager.ingestion import (
    IngestionIntegrationError,
    IngestionQueue,
    IngestionWorker,
)


load_dotenv(Path(__file__).resolve().parent / "document_manager" / ".env")

st.set_page_config(page_title="Knowledge Layer", page_icon="📄", layout="wide")


def get_config() -> StorageConfig:
    account_url = os.getenv("AZURE_STORAGE_ACCOUNT_URL", "").strip()
    container_name = os.getenv("AZURE_STORAGE_CONTAINER", "").strip()
    if hasattr(st, "secrets"):
        account_url = account_url or st.secrets.get("AZURE_STORAGE_ACCOUNT_URL", "").strip()
        container_name = container_name or st.secrets.get("AZURE_STORAGE_CONTAINER", "").strip()
    if not account_url or not container_name:
        raise ValueError(
            "Configure AZURE_STORAGE_ACCOUNT_URL and AZURE_STORAGE_CONTAINER."
        )
    try:
        max_mb = int(os.getenv("MAX_UPLOAD_SIZE_MB", "25"))
    except ValueError as exc:
        raise ValueError("MAX_UPLOAD_SIZE_MB must be an integer.") from exc
    if max_mb < 1:
        raise ValueError("MAX_UPLOAD_SIZE_MB must be greater than zero.")
    return StorageConfig(account_url, container_name, max_mb)


@st.cache_resource
def get_store():
    return BlobDocumentStore(get_config())


@st.cache_resource
def get_search():
    return DocumentSearch(SearchConfig.from_environment())


@st.cache_resource
def get_ingestion_worker():
    search_config = SearchConfig.from_environment()
    queue = IngestionQueue(search_config)
    worker = IngestionWorker(
        queue,
        get_store(),
        lambda: DocumentSearch(search_config),
    )
    worker.start()
    return worker


@st.fragment(run_every=2)
def render_ingestion_status():
    st.subheader("Background indexing")
    try:
        worker = get_ingestion_worker()
        jobs = worker.queue.list_recent()
    except (ValueError, IngestionIntegrationError) as exc:
        st.info(f"Background indexing is unavailable: {exc}")
        return

    if not jobs:
        st.caption("No ingestion jobs yet.")
        return

    st.dataframe(
        [
            {
                "Document": job.file_name,
                "Status": job.status,
                "Attempts": job.attempts,
                "Chunks": job.chunks_indexed,
                "Updated": job.updated_at,
                "Error": job.error or "",
            }
            for job in jobs
        ],
        hide_index=True,
        use_container_width=True,
    )
    for job in jobs:
        if job.status == "failed" and st.button(
            f'Retry "{job.file_name}"',
            key=f"retry-ingestion-{job.job_id}",
        ):
            try:
                if worker.queue.retry_failed(job.job_id):
                    st.rerun()
                else:
                    st.info("This job is no longer retryable or is already active.")
            except IngestionIntegrationError as exc:
                st.error(str(exc))


async def stream_search_results(
    search: DocumentSearch,
    query: str,
    store: BlobDocumentStore,
    results: list[dict],
) -> AsyncIterator[str]:
    async for result in search.search_stream(query):
        results.append(result)
        with st.container():
            title, download = st.columns([20, 1], vertical_alignment="center")
            with title:
                st.markdown(f"**{result['file_name']}**")
            with download:
                st.download_button(
                    " ",
                    data=lambda blob_name=result["blob_name"]: store.download(
                        blob_name
                    ),
                    file_name=result["file_name"],
                    key=f"search-download-{len(results)}-{result['blob_name']}",
                    help=f"Download original: {result['file_name']}",
                    icon=":material/download:",
                    type="tertiary",
                    width="content",
                    on_click="ignore",
                )
            st.text(result["content"])
        yield ""


st.sidebar.markdown(
    """
    <div style="display:flex;align-items:center;gap:0.65rem;padding:0.2rem 0 1rem;">
      <svg width="32" height="32" viewBox="0 0 32 32" role="img"
           aria-label="Knowledge Layer">
        <path d="M16 3 3 9.5 16 16 29 9.5 16 3Z" fill="#5B8DEF"/>
        <path d="m3 15.5 13 6.5 13-6.5M3 21 16 27.5 29 21"
              fill="none" stroke="#5B8DEF" stroke-width="2.5"
              stroke-linecap="round" stroke-linejoin="round"/>
      </svg>
      <div style="display:flex;flex-direction:column;line-height:1.2;">
        <span style="font-size:1.15rem;font-weight:700;color:inherit;">
          Knowledge Layer
        </span>
        <span style="font-size:0.72rem;opacity:0.72;">
          Powered By Antigray.ai
        </span>
      </div>
    </div>
    """,
    unsafe_allow_html=True,
)
page = st.sidebar.radio(
    "Menu",
    ["Document ingestion", "Search"],
    label_visibility="collapsed",
)

st.title("Knowledge Layer")
st.caption("Manage and search PDF, DOC, and DOCX documents.")

if message := st.session_state.pop("upload_message", None):
    st.success(message)
if message := st.session_state.pop("upload_index_error", None):
    st.warning(message)
if message := st.session_state.pop("delete_index_error", None):
    st.warning(message)

try:
    store = get_store()
    config = get_config()
except ValueError as exc:
    st.error(str(exc))
    st.info(
        "Set the storage account URL and container name in environment variables "
        "or Streamlit secrets. See README.md for setup."
    )
    st.stop()

if page == "Document ingestion":
    st.subheader("Upload a document")
    uploaded_file = st.file_uploader(
        "Choose a PDF, DOC, or DOCX file",
        type=["pdf", "doc", "docx"],
        accept_multiple_files=False,
    )
    if uploaded_file:
        st.caption(f"Maximum size: {config.max_upload_size_mb} MB")
        if st.button("Upload", type="primary", use_container_width=True):
            try:
                with st.spinner("Uploading..."):
                    document = store.upload(
                        uploaded_file.name,
                        uploaded_file.getvalue(),
                        uploaded_file.type,
                    )
                st.session_state["upload_message"] = (
                    f'Uploaded "{document.display_name}".'
                )
                try:
                    worker = get_ingestion_worker()
                    added, _ = worker.queue.enqueue_many([document])
                    if added:
                        st.session_state["upload_message"] += (
                            " Queued for background indexing."
                        )
                    else:
                        st.session_state["upload_message"] += (
                            " Indexing is already queued or in progress."
                        )
                except (ValueError, IngestionIntegrationError) as exc:
                    st.session_state["upload_index_error"] = (
                        f"Upload succeeded, but indexing could not be queued: {exc}"
                    )
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))
            except StorageError:
                st.error("Upload failed. Verify Azure Storage access and try again.")

    st.divider()
    st.subheader("Stored documents")

    try:
        documents = store.list_documents()
    except StorageError:
        st.error("Unable to load documents. Verify Azure Storage access and try again.")
    else:
        if not documents:
            st.info("No documents are stored in this container.")
        else:
            for index, document in enumerate(documents):
                columns = st.columns([5, 2, 1])
                with columns[0]:
                    st.write(document.display_name)
                with columns[1]:
                    size_kb = max(document.size / 1024, 0)
                    st.caption(f"{size_kb:.1f} KB")
                with columns[2]:
                    if st.button(
                        "Delete",
                        key=f"delete-{index}-{document.blob_name}",
                        use_container_width=True,
                    ):
                        st.session_state.pending_delete = document
                        st.rerun()

    pending = st.session_state.get("pending_delete")
    if pending:
        st.warning(f'Delete "{pending.display_name}"? This cannot be undone.')
        confirm, cancel = st.columns(2)
        with confirm:
            if st.button("Confirm delete", type="primary"):
                try:
                    try:
                        get_ingestion_worker().queue.cancel_for_blob(
                            pending.blob_name
                        )
                    except (ValueError, IngestionIntegrationError) as exc:
                        st.session_state["delete_index_error"] = (
                            f"Unable to cancel pending indexing: {exc}"
                        )
                    store.delete(pending.blob_name)
                    st.success(f'Deleted "{pending.display_name}".')
                    try:
                        get_search().delete_document(pending.blob_name)
                    except (ValueError, SearchIntegrationError, AzureError,
                            psycopg.Error) as exc:
                        st.session_state["delete_index_error"] = (
                            f"Blob deleted, but search-index cleanup failed: {exc}"
                        )
                    st.session_state.pop("pending_delete", None)
                    st.rerun()
                except BlobNotFoundError:
                    st.warning("This document no longer exists.")
                    st.session_state.pop("pending_delete", None)
                except (ValueError, StorageError):
                    st.error("The document could not be deleted.")
        with cancel:
            if st.button("Cancel"):
                st.session_state.pop("pending_delete", None)
                st.rerun()

    st.divider()
    if st.button("Index all stored documents"):
        try:
            worker = get_ingestion_worker()
            documents = store.list_documents()
            added, already_active = worker.queue.enqueue_many(documents)
            st.success(
                f"Queued {added} document(s) for background indexing; "
                f"{already_active} already queued or processing."
            )
        except (ValueError, StorageError, IngestionIntegrationError) as exc:
            st.error(f"Unable to queue indexing: {exc}")
    render_ingestion_status()
else:
    st.subheader("Hybrid search")
    st.caption(
        "Keyword matches require all query terms. Thresholded vector matches are "
        "also included, then Azure Semantic Ranker reorders the top three results."
    )
    query = st.text_input("Search documents")
    if st.button("Search", disabled=not query.strip()):
        with st.status("Searching documents...", expanded=True) as search_status:
            try:
                results: list[dict] = []
                st.write_stream(
                    stream_search_results(get_search(), query, store, results)
                )
                if not results:
                    st.info("No matching document chunks were found.")
                search_status.update(
                    label="Search complete",
                    state="complete",
                    expanded=True,
                )
            except (
                ValueError,
                SearchIntegrationError,
                AzureError,
                psycopg.Error,
            ) as exc:
                search_status.update(
                    label="Search failed",
                    state="error",
                    expanded=True,
                )
                st.error(f"Search is unavailable: {exc}")
