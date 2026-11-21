# DocumentManager

A Streamlit application for uploading, listing, and deleting PDF, DOC, and DOCX files in an **existing** Azure Blob Storage container.

## Prerequisites

- Python 3.11 or 3.12
- An existing Azure Storage account and private container
- Azure CLI for local development authentication
- RBAC permission to read/write/delete blobs, such as `Storage Blob Data Contributor`

The application does not create Azure resources, storage accounts, containers, or deployments.

## Setup

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Authenticate locally:

```powershell
az login
az account show
```

Configure environment variables in PowerShell:

```powershell
$env:AZURE_STORAGE_ACCOUNT_URL="https://<account-name>.blob.core.windows.net"
$env:AZURE_STORAGE_CONTAINER="<existing-container-name>"
$env:MAX_UPLOAD_SIZE_MB="25"
```

Do not add account keys, SAS tokens, or connection strings. See `.env.example` for variable names only.

## Run

```powershell
streamlit run app.py
```

Open the URL printed by Streamlit (normally `http://localhost:8501`). The app uploads each file under a generated blob identifier and preserves the sanitized original name as blob metadata.

## Tests

```powershell
python -m pip install pytest
python -m pytest -q
```

The focused tests mock Azure Blob Storage and do not create or contact Azure resources.

## Validation

```powershell
python -m compileall app.py document_manager tests
python -m pytest -q
```
