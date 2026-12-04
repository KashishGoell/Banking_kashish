"""Qdrant vector store (cosine similarity) holding chunk vectors + metadata payloads."""
from collections import defaultdict
from dataclasses import dataclass

from qdrant_client import QdrantClient, models


@dataclass
class Hit:
    score: float
    payload: dict


class VectorStore:
    def __init__(self, url: str, dim: int):
        self.client = QdrantClient(url=url, timeout=30)
        self.dim = dim

    def ensure(self, collection: str) -> None:
        if not self.client.collection_exists(collection):
            self.client.create_collection(collection, vectors_config=models.VectorParams(size=self.dim, distance=models.Distance.COSINE))
            for field in ("blob_path", "document_name"):
                self.client.create_payload_index(collection, field_name=field, field_schema=models.PayloadSchemaType.KEYWORD)

    def upsert(self, collection: str, points: list[models.PointStruct]) -> None:
        for i in range(0, len(points), 64):
            self.client.upsert(collection, points=points[i:i + 64], wait=True)

    def delete_blob(self, collection: str, blob_path: str) -> None:
        self.client.delete(collection, wait=True, points_selector=models.FilterSelector(filter=models.Filter(
            must=[models.FieldCondition(key="blob_path", match=models.MatchValue(value=blob_path))])))

    def count_blob(self, collection: str, blob_path: str) -> int:
        return self.client.count(collection, exact=True, count_filter=models.Filter(
            must=[models.FieldCondition(key="blob_path", match=models.MatchValue(value=blob_path))])).count

    def search(self, collection: str, vector: list[float], top_k: int) -> list[Hit]:
        """Return the top_k nearest chunks with raw scores; the caller applies the similarity threshold."""
        if not self.client.collection_exists(collection):
            return []
        res = self.client.query_points(collection, query=vector, limit=top_k, with_payload=True)
        return [Hit(score=float(p.score), payload=p.payload or {}) for p in res.points]

    def count(self, collection: str) -> int:
        if not self.client.collection_exists(collection):
            return 0
        return self.client.count(collection, exact=True).count

    def stats(self, collection: str) -> dict:
        if not self.client.collection_exists(collection):
            return {"collection": collection, "exists": False, "points": 0, "documents": []}
        per_doc: dict[str, dict] = defaultdict(lambda: {"chunks": 0, "pages": set()})
        offset = None
        while True:
            points, offset = self.client.scroll(collection, limit=256, offset=offset, with_vectors=False,
                                                with_payload=["document_name", "blob_path", "page_start", "page_end", "upload_date", "chunk_size"])
            for p in points:
                pl = p.payload or {}
                d = per_doc[pl.get("document_name", "?")]
                d["chunks"] += 1
                d["blob_path"] = pl.get("blob_path")
                d["upload_date"] = pl.get("upload_date")
                d["chunk_size"] = pl.get("chunk_size")
                d["pages"].update(range(pl.get("page_start", 1), pl.get("page_end", 1) + 1))
            if offset is None:
                break
        info = self.client.get_collection(collection)
        docs = [{"document_name": k, "chunks": v["chunks"], "pages": len(v["pages"]), "blob_path": v.get("blob_path"),
                 "upload_date": v.get("upload_date"), "chunk_size": v.get("chunk_size")} for k, v in sorted(per_doc.items())]
        return {"collection": collection, "exists": True, "points": self.count(collection), "status": str(info.status),
                "vector_size": self.dim, "distance": "cosine", "documents": docs}
