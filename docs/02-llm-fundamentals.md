# 02 - LLM Fundamentals

## Key concepts in a bank setting

**Tokens.** Models read and write *tokens*, sub-word pieces of about 4 characters of English each. Cost, latency and limits are all counted in tokens, not characters. `gpt-4o-mini` uses the `o200k_base` tokenizer, which this service uses (via `tiktoken`) to measure input size and budget the retrieved context. Billing always uses the authoritative `usage` field returned by Azure OpenAI.

**Context window.** This is the maximum number of tokens (system prompt + few-shot examples + retrieved context + question + answer) the model can attend to in one call: 128k for gpt-4o-mini. A large window is not a reason to send everything. More context means higher cost, slower answers, and relevant facts diluted by irrelevant ones ("lost in the middle"). We cap retrieved context at **3,000 tokens** and output at **500 tokens**.

**Hallucination.** An LLM predicts plausible text. It has no built-in notion of truth. Asked "what is Aurora Bank's ATM fee?", a model without context will confidently invent a number. Experiment E5 measures this by comparing unsupported statements with and without RAG.

**Why grounding is essential for a bank.** A made-up fee, deadline or eligibility rule is effectively mis-selling: customers act on it, and the bank carries regulatory and reputational risk. We therefore:

1. retrieve the bank's approved text (RAG)
2. instruct the model to answer only from it
3. force structured citations
4. reject any answer whose citations don't point at a retrieved chunk ("no source, no answer")
5. return a safe "not found" **without calling the model** when retrieval finds nothing relevant

## How the code applies this

| Requirement | Implementation |
|---|---|
| Log prompt / completion / total tokens for every call | `llm.py` logs an `llm_call` JSON line (and `embedding_call` for embeddings) with tokens read from `response.usage`, plus latency, attempts and parameters. The same numbers are in every `/ai/chat` response (`usage`) and in the `audit_log` table. |
| Maximum input size | **2,000 characters and 500 tokens** (`MAX_INPUT_CHARS`, `MAX_INPUT_TOKENS`). Larger questions are **rejected with 413** before any model call. Rejecting is better than silently truncating, because a cut-off question changes its meaning. Genuine banking questions are under 300 characters; anything longer is usually pasted documents or prompt-stuffing. |
| Configurable temperature, top_p, max_tokens | Environment variables (`TEMPERATURE`, `TOP_P`, `MAX_OUTPUT_TOKENS`, `EXPLAIN_TEMPERATURE`), visible at `GET /ai/config`. Each prompt template also records its intended parameters. |
| Context budget | `assistant.build_context()` adds chunks in score order until 3,000 tokens are used (`MAX_CONTEXT_TOKENS`). |

### Parameter choices

| Task | temperature | top_p | max_tokens | Reason |
|---|---|---|---|---|
| Policy Q&A (RAG) | **0.1** | 1.0 | 500 | Factual, repeatable answers. The same question should give the same fee every time (E2). |
| Transaction explanation | **0.3** | 1.0 | 600 | Facts come from tool data. Slight variety makes the wording more natural; the facts cannot drift. |
| JSON repair retry | 0.0 | 1.0 | 500 | Deterministic re-formatting only. |
| E5 judge | 0.0 | 1.0 | 400 | Deterministic evaluation. |

We change only temperature and leave top_p at 1.0. Tuning both at once makes their effects impossible to separate.

## Cost estimate per 1,000 questions

Live figures come from the audit log: `GET /ai/usage` (admin) or the **AI governance** page in the UI. Prices are configurable (`PRICE_*_PER_1M`). Defaults are the published Azure OpenAI pay-as-you-go global prices for **gpt-4o-mini** (USD 0.15 per 1M input tokens, 0.60 per 1M output tokens) and **text-embedding-3-small** (USD 0.02 per 1M tokens). Check the Azure pricing page for your region and deployment type, and update `.env` if they differ.

Worked example with the production configuration (top_k 4, 600-token chunks). Replace the token counts with the averages shown on the governance page after your run:

| Component | Tokens per question | Price (USD / 1M) | Cost per question |
|---|---|---|---|
| Query embedding | ~15 | 0.02 | $0.0000003 |
| Prompt (system + 2 few-shot + ~4 chunks + question) | ~2,100 | 0.15 | $0.000315 |
| Completion (JSON answer) | ~110 | 0.60 | $0.000066 |
| **Total** | | | **≈ $0.00038 → ≈ $0.38 per 1,000 answered questions** |

Questions blocked by guardrails or answered "not found" below the threshold cost **$0 in chat tokens**. A not-found answer costs only the query embedding. So blended traffic costs less than the per-answered-question figure. The governance page shows both numbers.

### How the token logs changed a design decision

The per-call `llm_call` logs show the prompt dominates the cost: about 95% of tokens per answer. Within the prompt, retrieved context is the largest part, so each extra chunk adds up to one chunk size (about 600 tokens). That made top_k a cost decision as well as a quality decision: E4 measures accuracy against prompt tokens for k = 2 / 4 / 8, and we keep the smallest k that reaches the best accuracy. It is also why the chat model is skipped entirely when nothing passes the similarity threshold.
