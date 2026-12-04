# Evidence pack (D6 / D8)

Generated automatically:

| File | Produced by |
|---|---|
| `smoke-test-results.md` | `docker compose --profile test run --rm smoke`. The header states whether the run used **real Azure** or the CI test doubles. Re-run it against real Azure before submitting. |
| `../../eval/results/*.csv`, `experiment-log.csv`, `summary.json` | `docker compose exec ai-assistant-service python experiments.py` |
| Audit sample | `docker compose exec ai-assistant-service tail -n 20 /app/data/audit.jsonl` or the UI **AI governance** page |

Screenshots to add here (real Azure run):

1. `01-compose-healthy.png`: `docker compose ps` with every service healthy, plus the UI **System health** page.
2. `02-blob-container.png`: Azure Portal → Storage account → Containers → `bank-policies` listing the documents.
3. `03-ingestion-log.png`: `docker compose logs seed` (documents, chunks, total points).
4. `04-qdrant-collection.png`: http://localhost:6333/dashboard → `bank_policies` with its point count, plus the UI **Knowledge base** stats.
5. `05-cited-answer.png`: a policy answer with citation chips in the UI.
6. `06-not-found.png`: the share-price question returning the safe "not found".
7. `07-tool-call.png`: "Explain my last three transactions" with the tool trace expanded.
8. `08-guardrail-block.png`: card number + injection, blocked and masked, plus the matching audit row.
9. `09-usage-cost.png`: **AI governance** tiles (tokens, cost per 1,000 questions).
10. `10-transfer-403.png`: Postman "A reads B's account → 403" and the idempotent transfer replay.
