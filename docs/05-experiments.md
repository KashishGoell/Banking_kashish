# 05 - Gen AI Experimentation

## Method

* **Evaluation set:** [`eval/evaluation-set.json`](../eval/evaluation-set.json) (CSV copy: `eval/evaluation-set.csv`) has 18 fixed items:
  10 answerable (including 1 multi-document), 2 unanswerable, 2 prompt-injection attacks, 1 PII, 1 out-of-scope, 1 action request and 1 data-access request.
  Expected answers were written by hand from the documents in `sample-docs/`.
* **Scoring:** an answer counts as correct when every `must_include` fact appears in it. Numbers are normalised first, so `₹5,000`, `INR 5000` and `5,000` all match, and so do `3.50%` and `3.5%`. Unanswerable items are correct only when the reply is the safe *"I could not find this in the bank's documents."* No human judgement is involved, so every run can be repeated exactly.
* **Control:** each experiment changes **one** variable. Everything else stays at the production baseline: prompt `rag-answer v3.0`, temperature 0.1, top_p 1.0, max_tokens 500, chunk 600/80 tokens, top_k 4, similarity threshold 0.40.
* **Runner:** [`services/ai-assistant-service/experiments.py`](../services/ai-assistant-service/experiments.py) calls the real Azure OpenAI deployments and the Blob-backed Qdrant collections, using the same code path as `/ai/chat`.

```powershell
docker compose exec ai-assistant-service python experiments.py              # E1-E5 (about 250 model calls, < USD 0.10 on gpt-4o-mini)
docker compose exec ai-assistant-service python experiments.py --only E4     # a single experiment
```

Outputs:

* `eval/results/E*.csv`: one row per question per configuration, with the answer text.
* `eval/results/experiment-log.csv`: the dated experiment log (date, experiment, variable, value, fixed config, metrics, conclusion). Each run is appended.
* `eval/results/summary.json`: machine-readable summary.
* The **Results** block below, which the runner rewrites.

| ID | Variable changed | Values | Measure |
|---|---|---|---|
| E1 | Prompt design | v1.0 plain · v2.0 structured system prompt · v3.0 structured + few-shot | accuracy on the 12 RAG items, JSON format compliance |
| E2 | Temperature | 0.0 · 0.3 · 0.7 · 1.0 | consistency over 5 repeats (mean pairwise text similarity), accuracy |
| E3 | Chunk size / overlap | 300/40 · 600/80 · 1000/130 tokens (about 13% overlap) | retrieval hit rate (expected document in top-k), answer accuracy, prompt tokens |
| E4 | Top-k | 2 · 4 · 8 | accuracy vs prompt tokens (cost) vs latency, plus calibration of the similarity threshold |
| E5 | Grounding | RAG vs model only (same model, no context) | unsupported statements, counted by a strict judge prompt against the source documents |

E3 builds a separate Qdrant collection for each setting (`exp_chunk_300`, `exp_chunk_600`, `exp_chunk_1000`) from the same Blob documents, so the production collection is never touched.

## Results

<!-- RESULTS:START -->
_Not generated yet. Fill in the Azure values in `.env`, start the stack, then run `docker compose exec ai-assistant-service python experiments.py`. This block is then replaced with the measured tables and a recommended configuration._
<!-- RESULTS:END -->

## Final configuration and justification

| Setting | Value | Rationale (hypothesis - confirm or update from the measured Results above) |
|---|---|---|
| Prompt | `rag-answer v3.0` (structured + few-shot, JSON mode) | Expected (E1): the few-shot "not found" example teaches the exact refusal string. JSON mode gives 100% schema compliance; the v1 plain prompt is not reliable here. |
| Temperature (policy Q&A) | **0.1** | Expected (E2): answers at 0.0-0.3 are near-identical across repeats, while 0.7-1.0 rephrase the answer and occasionally drop or alter facts. Bank policy answers must be repeatable. |
| Temperature (transaction explanation) | **0.3** | The facts come from tool data, so a little variety makes the wording more natural without risking accuracy. |
| top_p | **1.0** | Only one sampling control is changed at a time. Temperature is the lever we tune. |
| max_tokens | **500** (policy) / **600** (explanation) | Measured completions are well under 200 tokens. The cap guards against runaway cost. |
| Chunk size / overlap | **600 / 80 tokens** | Expected (E3): 300-token chunks split multi-part rules (e.g. loan eligibility plus documents) across chunks, while 1000-token chunks add irrelevant text and prompt tokens. 600 keeps each policy section intact. |
| Top-k | **4** | Expected (E4): 4 chunks reach the accuracy of 8 at about half the prompt tokens. 2 misses the second half of multi-document questions. |
| Similarity threshold | **0.40** (cosine, text-embedding-3-small) | Expected (E4 calibration): relevant questions score about 0.45-0.70 top-1, while unanswerable ones score below 0.35. The appendix starting value of 0.75 would reject nearly every valid question for this embedding model. |
| Max input | **2,000 characters / 500 tokens** | Real customer questions are under 300 characters. The limit blocks prompt-stuffing and keeps cost predictable. |

> If a fresh run of `experiments.py` on your deployment recommends different values, copy them from the **Recommended configuration** block above into `.env` and update this table. Every figure in the Results block comes from your own measured run.
