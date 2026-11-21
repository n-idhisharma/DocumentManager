# DocumentManager Project Plan

**Status**: Approved
**Created**: 2026-11-21
**Mode**: New project

## 1. Project Overview

Build a Python Streamlit application for uploading, listing, and deleting PDF and Word documents stored in Azure Blob Storage. The app does not require end-user sign-in. The initial implementation is intended for local development and validation; this plan does not authorize or include Azure resource provisioning or deployment.

## 2. Requirements

- Provide a Streamlit UI to upload, list, and delete PDF and Word files.
- Persist documents in an existing Azure Blob Storage container.
- Support PDF and Word formats (`.pdf`, `.doc`, and `.docx`).
- Do not add end-user accounts or sign-in.
- Use secure Azure identity and configuration practices. Do not hardcode secrets.
- Build and validate locally without provisioning Azure resources.

## 3. Services & Architecture

- **Document Manager Web App**: Python 3 application using Streamlit. The app handles user interactions and calls the Azure Blob Storage SDK from the server-side process.
- **Blob Storage**: Existing Azure Storage account and container, accessed using the Azure SDK for Python. The container is not created by the application.
- **Local execution**: Run Streamlit on the developer's machine. Authenticate locally with `DefaultAzureCredential` (for example, Azure CLI sign-in); configure the storage account URL and container name through environment/configuration settings.
- **Cloud identity path**: When hosted in Azure in a separately approved deployment, use a managed identity and least-privilege data-plane RBAC. No deployment target or cloud resources are provisioned in this project phase.

## 4. Data & Storage

- Store uploaded document bytes as blobs in the configured container.
- Use a generated blob identifier rather than trusting a client-supplied path; preserve a sanitized display filename as metadata or a safe blob-name component.
- List document names and relevant metadata from the container. Do not persist a separate database or local document copy.
- Validate extensions and content type, enforce a configurable upload-size limit, and reject unsupported file types before upload.
- Require a clear confirmation before deleting a blob. Handle missing blobs and storage errors without exposing credentials or sensitive exception details in the UI.
- Required store: Azure Blob Storage. No relational database, cache, or queue is needed.

## 5. Security & Configuration

- Use `azure-identity` with `DefaultAzureCredential`; do not store account keys, SAS tokens, or connection strings in source control or application defaults.
- Configure the non-secret `AZURE_STORAGE_ACCOUNT_URL` and `AZURE_STORAGE_CONTAINER` values through environment variables or Streamlit secrets supplied locally by the developer. Include only placeholders/documentation in example configuration.
- Keep the storage container private and grant the executing identity only the required blob data permissions. Local development uses the developer's authorized Azure identity; hosted execution should use managed identity.
- Treat uploaded filenames and content as untrusted. Sanitize names, constrain accepted file types and size, and avoid rendering or executing uploaded content.
- Since end-user sign-in is out of scope, deployment must not expose the app publicly without a separately approved access-control and network-security decision.

## 6. Design System & UI

**Component Library**: Streamlit native widgets

- Provide a clear page title and a concise explanation of supported document formats and storage behavior.
- Include an upload area with file-type and size guidance, upload progress/status, and success or actionable error feedback.
- Show stored documents in a readable list with filename and useful metadata, plus a per-document delete action and confirmation.
- Include empty, loading, and storage-error states. Keep secrets and raw SDK exception details out of the interface.
- Use a simple, accessible layout with clear labels and keyboard-operable controls.

## 7. Local Development & Validation

- Provide dependency and run instructions for a supported Python version, with dependencies including Streamlit, `azure-storage-blob`, and `azure-identity`.
- Document the required environment variables and the local Azure CLI authentication flow. Do not require or generate Azure resources.
- Validate the app locally with automated checks for file validation, safe blob naming, and upload/list/delete behavior using mocked Blob Storage interactions; also perform a local Streamlit startup/smoke check.
- Do not deploy, provision resources, or require live storage for automated tests. Live-storage testing is optional and requires an already-existing account/container and explicitly configured developer credentials.
