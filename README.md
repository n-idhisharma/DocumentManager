# Document Manager and Azure AI Hybrid Search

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

Open the URL printed by Streamlit (normally `http://localhost:8501`). Use the sidebar to switch between **Document ingestion** and **Search**. Uploads are stored in Blob Storage and queued for indexing; **Index all stored documents** queues existing documents in one database transaction. A background worker processes one document at a time, retries transient failures up to three times, and records status in PostgreSQL. The ingestion page refreshes status automatically and allows failed jobs to be retried. Azure AI Search chunk uploads are sent in batches of up to 500; pgvector retains the corresponding vectors locally.
<img width="1256" height="526" alt="image" src="https://github.com/user-attachments/assets/b8073213-592c-4b07-bbfd-c6480cd2ecf6" />

<img width="1261" height="383" alt="image" src="https://github.com/user-attachments/assets/ef3d77d6-2f14-4bcc-ae00-f86ec8ea2144" />


The worker runs in the Streamlit process, while its queue is persisted in PostgreSQL. Pending jobs survive an app restart and are reclaimed if a worker lease expires. For a larger deployment, run the same queue consumer as a separately managed worker service rather than scaling the Streamlit process.

Azure AI Search requires all query terms for keyword matches, combines those results with vector matches above a 0.8 similarity score, and then applies Semantic Ranker to the top three results.

## Embedding model

Embeddings are generated locally with [FastEmbed](https://github.com/qdrant/fastembed) using `BAAI/bge-small-en-v1.5` (384 dimensions). The same model embeds document chunks at indexing time and search queries at query time, and its dimension sets the Azure AI Search vector field and the pgvector column. The model is downloaded on first use. To change it, update `EMBEDDING_MODEL` and `EMBEDDING_DIMENSIONS` in `document_manager/search.py`, then recreate the search index and pgvector table and re-index all documents.

## Architecture and data flow

```mermaid
flowchart LR
    User[User / Browser]
    UI[Streamlit app]
    Blob[Azure Blob Storage<br/>Original documents]
    Queue[(PostgreSQL<br/>Durable ingestion queue)]
    Worker[Background worker<br/>Single bounded consumer]
    Extract[Text extraction<br/>pypdf / python-docx / antiword]
    Embed[FastEmbed<br/>BAAI/bge-small-en-v1.5]
    PG[(PostgreSQL + pgvector<br/>Chunk text and embeddings)]
    AIS[Azure AI Search<br/>Chunk index]

    User -->|Upload| UI
    UI -->|Store original| Blob
    UI -->|Enqueue blob ID and filename| Queue
    Queue -->|Claim, lease, retry| Worker
    Worker -->|Download source| Blob
    Worker --> Extract
    Extract -->|Text chunks| Embed
    Embed -->|Embeddings and chunk metadata| PG
    Embed -->|Batches of up to 500 chunks| AIS

    User -->|Search query| UI
    UI -->|Async local query embedding| Embed
    UI -->|Async hybrid HTTP query| AIS
    AIS -->|Ranked top 3 streamed via httpx + ijson| UI
    UI -->|On-demand authenticated download| Blob
    UI --> User
```

Original files remain in Blob Storage. PostgreSQL stores the durable job queue and a pgvector copy of indexed chunks and embeddings; Azure AI Search serves the hybrid keyword/vector queries and semantic reranking. Each ingestion job processes one document at a time, retries failures up to three times, and exposes status in the Streamlit UI. Search uses an asynchronous HTTP response stream; `ijson` parses ranked hits incrementally and Streamlit renders each result as it arrives, up to three results. Azure AI Search returns ranked JSON rather than server-pushed events, so the UI streams results as response data arrives. Each result has a small download icon beside its title; activating it fetches the original from Blob Storage using the app's Azure identity without exposing a public Blob URL.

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
