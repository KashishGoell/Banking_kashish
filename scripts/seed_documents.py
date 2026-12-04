"""Upload the five bank policy documents to Azure Blob Storage THROUGH document-service, then run ingestion.

Runs automatically as the one-shot `seed` service on `docker compose up`, and is safe to re-run: uploads overwrite the
same blob names and ingestion skips unchanged documents (no duplicate chunks).
The sixth document (sample-docs/demo-upload/) is deliberately NOT seeded - upload it live during the demo.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from http_client import ApiError, login, request, wait_for_gateway  # noqa: E402

DOCS = Path(__file__).resolve().parent.parent / "sample-docs"
SEED = [
    ("savings-account-terms.pdf", "application/pdf"),
    ("fees-and-charges-schedule.pdf", "application/pdf"),
    ("personal-loan-eligibility-policy.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ("card-dispute-procedure.txt", "text/plain"),
    ("customer-privacy-policy.txt", "text/plain"),
]


def main() -> int:
    wait_for_gateway()
    token = login(os.environ.get("ADMIN_EMAIL", "admin@aurora.bank"), os.environ["ADMIN_PASSWORD"])
    print("[seed] signed in as admin")
    for name, ctype in SEED:
        try:
            r = request("POST", "/documents", token, files={"file": (name, (DOCS / name).read_bytes(), ctype)})
            print(f"[seed] uploaded {r['blob_path']} ({r['size']} bytes)")
        except ApiError as exc:
            if exc.status in (502, 503):
                print(f"[seed] SKIPPED - {exc.body['error']['message'] if isinstance(exc.body, dict) else exc.body}")
                print("[seed] Fill AZURE_STORAGE_CONNECTION_STRING in .env, then: docker compose up -d --force-recreate document-service ai-assistant-service && docker compose run --rm seed")
                return 0
            raise
    try:
        report = request("POST", "/ai/ingest", token, body={}, timeout=600)
    except ApiError as exc:
        print(f"[seed] ingestion not run: {exc}")
        print("[seed] Fill the AZURE_OPENAI_* values in .env, recreate ai-assistant-service, then: docker compose run --rm seed")
        return 0
    print(f"[seed] ingestion into '{report['collection']}' (chunk {report['chunk_size_tokens']}/{report['chunk_overlap_tokens']} tokens): {report['summary']}")
    for d in report["documents"]:
        print(f"[seed]   {d['status']:<9} {d['document_name']:<42} chunks={d.get('chunks', 0)} pages={d.get('pages', '-')}")
    print(f"[seed] total points in collection: {report['total_points_in_collection']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
