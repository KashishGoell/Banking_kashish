# Submission checklist (Appendix E) with evidence

Every item links to the real output that proves it. `checklist/NN-*.png` are screenshots of the actual commands and their output (the `.txt` next to each one is the raw text). `screenshots/NN-*.png` are browser screenshots of the running application.

| # | Checklist item | Status | Evidence |
|---|---|---|---|
| 1 | Repository link with commit history | ✅ | [checklist/01-repository-commit-history.png](checklist/01-repository-commit-history.png) |
| 2 | README tested on a clean clone | ✅ | [checklist/02-clean-clone-readme-test.png](checklist/02-clean-clone-readme-test.png): fresh `git clone` → `setup-env` → `docker compose up` → smoke test |
| 3 | `docker compose up` starts every service | ✅ | [checklist/03-docker-compose-up-all-services.png](checklist/03-docker-compose-up-all-services.png), [screenshots/40-system-health-all-services.png](screenshots/40-system-health-all-services.png) |
| 4 | All core banking acceptance checks pass (B1 to B7) | ✅ | [checklist/04-core-banking-B1-B7.png](checklist/04-core-banking-B1-B7.png), [smoke-test-results.md](smoke-test-results.md), browser screenshots 02-21b and 35 |
| 5 | Five or more documents present in Azure Blob Storage | ✅ | [checklist/05-five-documents-in-azure-blob.png](checklist/05-five-documents-in-azure-blob.png) (`az storage blob list` against the real storage account), [screenshots/41-admin-knowledge-base-5-blob-documents-and-vectors.png](screenshots/41-admin-knowledge-base-5-blob-documents-and-vectors.png) |
| 6 | Vector database populated; ingestion re-run does not duplicate chunks | ✅ | [checklist/06-vector-db-populated-no-duplicates.png](checklist/06-vector-db-populated-no-duplicates.png), [screenshots/43-admin-upload-new-document-and-ingestion-report.png](screenshots/43-admin-upload-new-document-and-ingestion-report.png), [screenshots/50-qdrant-collection-bank_policies.png](screenshots/50-qdrant-collection-bank_policies.png) |
| 7 | Cited answers and "not found" behaviour demonstrated | ✅ | [checklist/07-cited-answers-and-not-found.png](checklist/07-cited-answers-and-not-found.png), screenshots 23-26, 42, 45 |
| 8 | Token usage logged for every AI call | ✅ | [checklist/08-token-usage-logged-every-call.png](checklist/08-token-usage-logged-every-call.png), [screenshots/46-admin-ai-governance-tokens-cost-outcomes.png](screenshots/46-admin-ai-governance-tokens-cost-outcomes.png) |
| 9 | PII masking and injection blocking demonstrated | ✅ | [checklist/09-pii-masking-and-injection-blocking.png](checklist/09-pii-masking-and-injection-blocking.png), screenshots 28-33 |
| 10 | Audit log sample included, with no unmasked PII | ✅ | [checklist/10-audit-log-no-unmasked-pii.png](checklist/10-audit-log-no-unmasked-pii.png), [screenshots/47-admin-ai-governance-full-audit-log.png](screenshots/47-admin-ai-governance-full-audit-log.png), [../06-governance.md](../06-governance.md) |
| 11 | Experiment log with E1 to E5 and a final configuration | ✅ | [checklist/11-experiment-log-E1-E5-final-config.png](checklist/11-experiment-log-E1-E5-final-config.png), [../05-experiments.md](../05-experiments.md), [../../eval/results/](../../eval/results/) |
| 12 | No secrets in the repository (checked) | ✅ | [checklist/12-no-secrets-in-repository.png](checklist/12-no-secrets-in-repository.png) |
| 13 | Architecture document, governance note and Postman collection included | ✅ | [checklist/13-architecture-governance-postman.png](checklist/13-architecture-governance-postman.png) (includes a Newman run of all 58 requests), [../architecture.md](../architecture.md), [../06-governance.md](../06-governance.md), [../../postman/](../../postman/) |

## Demo-script screenshots (Section 8 of the brief)

| Demo step | Screenshots |
|---|---|
| 1. `docker compose up`, all services healthy | checklist/03, screenshots/40 |
| 2. Register two customers, log in, open an account each | screenshots/01-11 |
| 3. Deposit, transfer, both balances, notification | screenshots/12-19, 35, 49 |
| 4. Customer A cannot read customer B's account (403) | screenshots/20, 21a, 21b |
| 5. Admin uploads a new policy document and ingests it; new chunks | screenshots/41, 43, 44, 50 |
| 6. Question answered only by the new document, with citation | screenshots/42 (before upload: not found) → 45 (after: cited) |
| 7. Question not in any document: safe "not found" | screenshots/26 |
| 8. Explain last three transactions: tool call + plain-language answer | screenshots/27 |
| 9. Card number + injection: masking, block, audit entries | screenshots/28, 47, checklist/10 |
| 10. Token usage, experiment log, final configuration | screenshots/46, checklist/08, checklist/11 |

Infrastructure: [screenshots/51-rabbitmq-queues-notification-events.png](screenshots/51-rabbitmq-queues-notification-events.png), [screenshots/52-rabbitmq-exchange-bank-events.png](screenshots/52-rabbitmq-exchange-bank-events.png).

> Still to add by hand: an Azure Portal screenshot of the `bank-policies` container (Storage account → Containers), which needs your portal sign-in. Save it as `docs/evidence/screenshots/53-azure-portal-blob-container.png`.
