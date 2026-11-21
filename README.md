# DocumentManager

A Streamlit application for uploading, listing, deleting, and searching PDF, DOC, and DOCX files in an **existing** Azure Blob Storage container. Document chunks are embedded locally, stored in PostgreSQL with pgvector, and indexed in Azure AI Search for hybrid keyword and vector search.

## Prerequisites

- Python 3.11 or 3.12
- An existing Azure Storage account and private container
- Azure CLI for local development authentication
- RBAC permission to read/write/delete blobs, such as `Storage Blob Data Contributor`
- Docker Desktop for local PostgreSQL with pgvector
- An Azure AI Search service (the Free tier is sufficient for a small prototype)

The application does not create Azure Storage resources. Create or configure Azure AI Search separately and provide its endpoint and admin key in the local environment file.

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

Merge the relevant variables from `.env.example` into `document_manager/.env`, preserving its existing Blob Storage settings. Keep this file local; it contains the Search admin key and local database password. The app loads this file at startup.

For local pgvector, choose a strong `PGVECTOR_PASSWORD` in the same file. Then start the database from the project root:

```powershell
docker compose --env-file document_manager/.env up -d
```

The database is bound to localhost on port 54329. The app enables the pgvector extension and creates its chunk table on first use. The local embedding model is downloaded on first indexing. Legacy `.doc` files require `antiword`; PDF and DOCX are handled directly.

## Run

```powershell
streamlit run app.py
```

Open the URL printed by Streamlit (normally `http://localhost:8501`). Use the sidebar to switch between **Document ingestion** and **Search**. Uploads are stored in Blob Storage and indexed for hybrid search. Use **Index all stored documents** to ingest documents already in the container. Azure AI Search requires all query terms for keyword matches, combines those results with vector matches above a 0.8 similarity score, and then applies Semantic Ranker to the top three results. pgvector retains the corresponding vectors locally.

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
