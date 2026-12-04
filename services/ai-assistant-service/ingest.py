"""Ingestion pipeline: Azure Blob Storage -> extract -> chunk (with overlap) -> Azure OpenAI embeddings -> Qdrant.

Re-ingestion is incremental and never duplicates chunks:
* unchanged blob (same SHA-256 and chunk settings) -> skipped
* changed blob -> its old points are deleted, then new points are written
* blob removed from the container -> its points are deleted
Point IDs are deterministic (uuid5 of blob path + content hash + chunk settings + index), so even a retried
upsert overwrites instead of duplicating.
"""
import hashlib
import logging
import threading
import time
import uuid
from datetime import datetime, timezone

from azure.storage.blob import BlobServiceClient
from psycopg.types.json import Jsonb
from qdrant_client import models

from chunking import chunk_pages
from core import log_event
from extract import extract_pages

SUPPORTED = (".pdf", ".docx", ".txt")
NAMESPACE = uuid.UUID("6f1d3c52-8a4b-4f0e-9a51-0b7f6c2d9e11")


class Ingestor:
    def __init__(self, settings, llm, store, pool):
        self.settings = settings
        self.llm = llm
        self.store = store
        self.pool = pool
        self._lock = threading.Lock()
        self._blob_client = None
        self.last_report: dict | None = None

    def container(self):
        if not self.settings.blob_configured:
            raise RuntimeError("Azure Blob Storage is not configured (AZURE_STORAGE_CONNECTION_STRING)")
        if self._blob_client is None:
            self._blob_client = BlobServiceClient.from_connection_string(self.settings.azure_storage_connection_string)
        return self._blob_client.get_container_client(self.settings.azure_storage_container)

    def _state(self, collection: str) -> dict[str, dict]:
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT blob_path,sha256,chunk_size,chunk_overlap,chunks FROM ingested_documents WHERE collection=%s", (collection,)).fetchall()
        return {r[0]: {"sha256": r[1], "chunk_size": r[2], "chunk_overlap": r[3], "chunks": r[4]} for r in rows}

    def run(self, triggered_by: str, collection: str | None = None, chunk_size: int | None = None,
            overlap: int | None = None, force: bool = False) -> dict:
        collection = collection or self.settings.qdrant_collection
        chunk_size = chunk_size or self.settings.chunk_size_tokens
        overlap = self.settings.chunk_overlap_tokens if overlap is None else overlap
        with self._lock:  # one ingestion at a time
            return self._run(triggered_by, collection, chunk_size, overlap, force)

    def _run(self, triggered_by, collection, chunk_size, overlap, force) -> dict:
        started = time.perf_counter()
        self.store.ensure(collection)
        container = self.container()
        container_name = self.settings.azure_storage_container
        state = self._state(collection)
        report = {"collection": collection, "container": container_name, "chunk_size_tokens": chunk_size,
                  "chunk_overlap_tokens": overlap, "documents": [], "embedding_tokens": 0}
        log_event("ingestion_started", collection=collection, container=container_name, chunk_size=chunk_size, overlap=overlap, triggered_by=triggered_by)
        seen = set()
        for blob in container.list_blobs(include=["metadata"]):
            if not blob.name.lower().endswith(SUPPORTED):
                continue
            blob_path = f"{container_name}/{blob.name}"
            seen.add(blob_path)
            entry = {"document_name": blob.name, "blob_path": blob_path}
            try:
                data = container.get_blob_client(blob.name).download_blob().readall()
                sha = hashlib.sha256(data).hexdigest()
                prior = state.get(blob_path)
                unchanged = (prior and prior["sha256"] == sha and prior["chunk_size"] == chunk_size
                             and prior["chunk_overlap"] == overlap and self.store.count_blob(collection, blob_path) == prior["chunks"])
                if unchanged and not force:
                    entry.update(status="unchanged", chunks=prior["chunks"])
                    log_event("ingestion_document", **entry)
                    report["documents"].append(entry)
                    continue
                pages = extract_pages(blob.name, data)
                chunks = chunk_pages(pages, chunk_size, overlap)
                upload_date = (blob.metadata or {}).get("upload_date") or (blob.last_modified.isoformat() if blob.last_modified else None)
                vectors, tokens = [], 0
                for i in range(0, len(chunks), 16):
                    emb = self.llm.embed([c.text for c in chunks[i:i + 16]], purpose="ingestion")
                    vectors.extend(emb.vectors)
                    tokens += emb.tokens
                points = []
                for chunk, vector in zip(chunks, vectors):
                    chunk_id = f"{blob.name}#c{chunk.index:03d}"
                    points.append(models.PointStruct(
                        id=str(uuid.uuid5(NAMESPACE, f"{blob_path}|{sha}|{chunk_size}|{overlap}|{chunk.index}")),
                        vector=vector,
                        payload={"document_name": blob.name, "blob_path": blob_path, "page": chunk.page_start,
                                 "page_start": chunk.page_start, "page_end": chunk.page_end, "chunk_id": chunk_id,
                                 "chunk_index": chunk.index, "chunk_tokens": chunk.tokens, "upload_date": upload_date,
                                 "content_sha256": sha, "chunk_size": chunk_size, "chunk_overlap": overlap,
                                 "ingested_at": datetime.now(timezone.utc).isoformat(), "text": chunk.text}))
                self.store.delete_blob(collection, blob_path)  # replace old version -> no duplicates
                self.store.upsert(collection, points)
                with self.pool.connection() as conn:
                    conn.execute("""INSERT INTO ingested_documents(collection,blob_path,document_name,sha256,etag,chunk_size,chunk_overlap,chunks,pages,upload_date,ingested_at)
                                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now())
                                    ON CONFLICT (collection,blob_path) DO UPDATE SET sha256=EXCLUDED.sha256, etag=EXCLUDED.etag,
                                      chunk_size=EXCLUDED.chunk_size, chunk_overlap=EXCLUDED.chunk_overlap, chunks=EXCLUDED.chunks,
                                      pages=EXCLUDED.pages, upload_date=EXCLUDED.upload_date, ingested_at=now()""",
                                 (collection, blob_path, blob.name, sha, blob.etag, chunk_size, overlap, len(points), len(pages), upload_date))
                entry.update(status="updated" if prior else "new", pages=len(pages), chunks=len(points), embedding_tokens=tokens)
                report["embedding_tokens"] += tokens
            except Exception as exc:
                entry.update(status="error", error=f"{exc.__class__.__name__}: {str(exc)[:160]}")
                log_event("ingestion_error", level=logging.ERROR, document=blob.name, error=entry["error"])
            log_event("ingestion_document", **{k: v for k, v in entry.items()})
            report["documents"].append(entry)

        for blob_path in set(state) - seen:  # blobs deleted from the container
            self.store.delete_blob(collection, blob_path)
            with self.pool.connection() as conn:
                conn.execute("DELETE FROM ingested_documents WHERE collection=%s AND blob_path=%s", (collection, blob_path))
            entry = {"document_name": blob_path.split("/", 1)[-1], "blob_path": blob_path, "status": "removed", "chunks": 0}
            log_event("ingestion_document", **entry)
            report["documents"].append(entry)

        statuses = [d["status"] for d in report["documents"]]
        report["summary"] = {s: statuses.count(s) for s in ("new", "updated", "unchanged", "removed", "error")}
        report["total_points_in_collection"] = self.store.count(collection)
        report["duration_ms"] = round((time.perf_counter() - started) * 1000, 1)
        report["completed_at"] = datetime.now(timezone.utc).isoformat()
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO ingestion_runs(triggered_by,collection,report) VALUES (%s,%s,%s)", (triggered_by, collection, Jsonb(report)))
        log_event("ingestion_completed", collection=collection, summary=report["summary"],
                  total_points=report["total_points_in_collection"], embedding_tokens=report["embedding_tokens"])
        if collection == self.settings.qdrant_collection:
            self.last_report = report
        return report

    def runs(self, limit: int = 20) -> list[dict]:
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT id,ts,triggered_by,collection,report FROM ingestion_runs ORDER BY id DESC LIMIT %s", (limit,)).fetchall()
        return [{"id": r[0], "ts": r[1], "triggered_by": r[2], "collection": r[3], "report": r[4]} for r in rows]
