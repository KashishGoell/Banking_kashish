"""document-service: upload, list, fetch and delete bank policy documents in Azure Blob Storage (ADMIN only).

The Blob container (default `bank-policies`) is this service's data store. Uploads/deletes publish
`document.uploaded` / `document.deleted` events so ai-assistant-service can re-ingest incrementally.
"""
import asyncio
import hashlib
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.storage.blob import BlobServiceClient, ContentSettings
from fastapi import Depends, File, HTTPException, UploadFile
from fastapi.responses import Response

from core import create_app, log_event, require_admin
from events import EventBus, new_event

CONNECTION_STRING = os.getenv("AZURE_STORAGE_CONNECTION_STRING", "")
CONTAINER = os.getenv("AZURE_STORAGE_CONTAINER", "bank-policies")
MAX_BYTES = int(os.getenv("MAX_DOCUMENT_MB", "10")) * 1024 * 1024
CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt": "text/plain; charset=utf-8",
}
bus = EventBus()
_client: BlobServiceClient | None = None


def container_client():
    global _client
    if not CONNECTION_STRING or "<" in CONNECTION_STRING or "UseDevelopmentStorage" in CONNECTION_STRING:
        raise HTTPException(503, "Azure Blob Storage is not configured (set AZURE_STORAGE_CONNECTION_STRING)")
    if _client is None:
        _client = BlobServiceClient.from_connection_string(CONNECTION_STRING)
    return _client.get_container_client(CONTAINER)


@asynccontextmanager
async def lifespan(_):
    try:
        await asyncio.to_thread(lambda: container_client().create_container())
        log_event("blob_container_created", container=CONTAINER)
    except ResourceExistsError:
        log_event("blob_container_ready", container=CONTAINER)
    except Exception as exc:
        log_event("blob_container_unavailable", level=logging.WARNING, error=getattr(exc, "detail", exc.__class__.__name__))
    yield
    await bus.close()


app = create_app("Aurora Document Service", lifespan)


def safe_name(filename: str) -> str:
    base = os.path.basename(filename or "").strip()
    stem, ext = os.path.splitext(base)
    ext = ext.lower()
    if ext not in CONTENT_TYPES:
        raise HTTPException(400, "Only PDF, DOCX and TXT documents are accepted")
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-.").lower()[:100]
    if not stem:
        raise HTTPException(400, "Invalid file name")
    return stem + ext


@app.get("/health")
def health():
    try:
        container_client().get_container_properties()
        return {"status": "healthy", "service": "document-service", "blob_storage": "connected", "container": CONTAINER}
    except HTTPException as exc:
        return {"status": "degraded", "service": "document-service", "blob_storage": "not_configured", "detail": exc.detail}
    except Exception as exc:
        return {"status": "degraded", "service": "document-service", "blob_storage": "unreachable", "detail": exc.__class__.__name__}


@app.post("/documents", status_code=201)
async def upload(file: UploadFile = File(...), admin: dict = Depends(require_admin)):
    name = safe_name(file.filename)
    data = await file.read()
    if not data:
        raise HTTPException(400, "The file is empty")
    if len(data) > MAX_BYTES:
        raise HTTPException(413, f"File exceeds the {MAX_BYTES // (1024 * 1024)} MB limit")
    sha256 = hashlib.sha256(data).hexdigest()
    uploaded_at = datetime.now(timezone.utc).isoformat()

    def _upload():
        blob = container_client().get_blob_client(name)
        existed = blob.exists()
        blob.upload_blob(data, overwrite=True,
                         content_settings=ContentSettings(content_type=CONTENT_TYPES[os.path.splitext(name)[1]]),
                         metadata={"upload_date": uploaded_at, "uploaded_by": admin["user_id"], "sha256": sha256})
        return existed, blob.url

    try:
        existed, url = await asyncio.to_thread(_upload)
    except HTTPException:
        raise
    except Exception as exc:
        log_event("blob_upload_failed", level=logging.ERROR, error=exc.__class__.__name__)
        raise HTTPException(502, f"Blob upload failed: {exc.__class__.__name__}")
    log_event("document_uploaded", blob=name, size=len(data), replaced=existed, sha256=sha256[:12])
    await bus.publish_best_effort("document.uploaded", new_event("document.uploaded", blob_name=name, container=CONTAINER, sha256=sha256))
    return {"name": name, "container": CONTAINER, "blob_path": f"{CONTAINER}/{name}", "size": len(data), "sha256": sha256,
            "replaced_existing": existed, "uploaded_at": uploaded_at, "next_step": "POST /ai/ingest to (re)index"}


@app.get("/documents")
def list_documents(_: dict = Depends(require_admin)):
    try:
        blobs = container_client().list_blobs(include=["metadata"])
        items = [{
            "name": b.name,
            "blob_path": f"{CONTAINER}/{b.name}",
            "size": b.size,
            "content_type": b.content_settings.content_type if b.content_settings else None,
            "last_modified": b.last_modified,
            "upload_date": (b.metadata or {}).get("upload_date"),
            "etag": b.etag,
        } for b in blobs]
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, f"Blob listing failed: {exc.__class__.__name__}")
    return {"container": CONTAINER, "count": len(items), "documents": items}


@app.get("/documents/{name}")
def fetch_document(name: str, _: dict = Depends(require_admin)):
    try:
        blob = container_client().get_blob_client(name)
        props = blob.get_blob_properties()
        data = blob.download_blob().readall()
    except HTTPException:
        raise
    except ResourceNotFoundError:
        raise HTTPException(404, "Document not found")
    except Exception as exc:
        raise HTTPException(502, f"Blob download failed: {exc.__class__.__name__}")
    return Response(content=data, media_type=props.content_settings.content_type or "application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.delete("/documents/{name}")
async def delete_document(name: str, _: dict = Depends(require_admin)):
    try:
        await asyncio.to_thread(lambda: container_client().get_blob_client(name).delete_blob())
    except HTTPException:
        raise
    except ResourceNotFoundError:
        raise HTTPException(404, "Document not found")
    except Exception as exc:
        raise HTTPException(502, f"Blob delete failed: {exc.__class__.__name__}")
    log_event("document_deleted", blob=name)
    await bus.publish_best_effort("document.deleted", new_event("document.deleted", blob_name=name, container=CONTAINER))
    return {"deleted": name, "next_step": "POST /ai/ingest removes its chunks from the vector database"}
