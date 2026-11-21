import os

import streamlit as st
from dotenv import load_dotenv

from document_manager.storage import (
    BlobDocumentStore,
    BlobNotFoundError,
    StorageConfig,
    StorageError,
)


load_dotenv()

st.set_page_config(page_title="DocumentManager", page_icon="📄", layout="wide")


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


st.title("DocumentManager")
st.caption("Upload, list, and delete PDF, DOC, and DOCX documents.")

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
            st.success(f'Uploaded "{document.display_name}".')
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
                if st.button("Delete", key=f"delete-{index}-{document.blob_name}",
                             use_container_width=True):
                    st.session_state.pending_delete = document
                    st.rerun()

pending = st.session_state.get("pending_delete")
if pending:
    st.warning(f'Delete "{pending.display_name}"? This cannot be undone.')
    confirm, cancel = st.columns(2)
    with confirm:
        if st.button("Confirm delete", type="primary"):
            try:
                store.delete(pending.blob_name)
                st.success(f'Deleted "{pending.display_name}".')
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
