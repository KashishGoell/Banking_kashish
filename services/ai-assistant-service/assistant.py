"""AI Assistant orchestration: guardrails -> (RAG | tool-calling) -> output checks -> audit."""
import json
import time
from dataclasses import asdict, dataclass, field, replace

from core import correlation_id_var, log_event
from guardrails import (DISCLAIMER, NOT_FOUND, check_scope, detect_injection, enforce_grounding, mask_pii,
                        parse_model_json, sanitise_output, transaction_intent, wants_human)
from llm import LLMContentFiltered, LLMError
from tokens import count_tokens, estimate_cost, truncate_tokens
from tools import TOOL_SPECS, ToolExecutor

CONTENT_FILTER_MESSAGE = ("I can't help with that request because it was flagged by the bank's content-safety filter. "
                          "Please rephrase your banking question.")
INJECTION_MESSAGE = ("I can't do that. I follow Aurora Bank's safety rules and can't reveal or change my instructions. "
                     "Ask me about bank products, fees, policies or your own transactions.")


@dataclass
class RunConfig:
    """Per-request generation/retrieval settings (defaults from env; experiments override one variable at a time)."""
    rag_version: str
    temperature: float
    top_p: float
    max_tokens: int
    top_k: int
    threshold: float
    collection: str
    use_rag: bool = True
    max_context_tokens: int = 3000


@dataclass
class Outcome:
    answer: str
    mode: str
    guardrail: str
    sources: list = field(default_factory=list)
    confidence: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    embedding_tokens: int = 0
    retrieved: list = field(default_factory=list)
    top_score: float | None = None
    tool_calls: list = field(default_factory=list)
    template: str | None = None
    details: dict = field(default_factory=dict)
    escalation_ticket: str | None = None
    format_valid: bool | None = None
    model_called: bool = False

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class Assistant:
    def __init__(self, settings, llm, store, prompts, audit):
        self.settings = settings
        self.llm = llm
        self.store = store
        self.prompts = prompts
        self.audit = audit

    def default_config(self) -> RunConfig:
        s = self.settings
        return RunConfig(rag_version=s.prompt_rag_version, temperature=s.temperature, top_p=s.top_p,
                         max_tokens=s.max_output_tokens, top_k=s.top_k, threshold=s.similarity_threshold,
                         collection=s.qdrant_collection, max_context_tokens=s.max_context_tokens)

    # ------------------------------------------------------------------ public entry points
    def chat(self, user: dict, question: str, top_k: int | None = None) -> dict:
        started = time.perf_counter()
        masked, pii = mask_pii(question)
        cfg = self.default_config()
        if top_k:
            cfg = replace(cfg, top_k=max(1, min(10, top_k)))
        outcome = self._guard_and_route(user, masked, cfg)
        return self._finish(user, "/ai/chat", masked, pii, outcome, cfg, started)

    def explain(self, user: dict, account_id: int | None, limit: int, question: str | None = None) -> dict:
        started = time.perf_counter()
        text = question or f"Explain my last {limit} transactions" + (f" on account id {account_id}." if account_id else ".")
        masked, pii = mask_pii(text)
        if question:
            inj = detect_injection(masked)
            if inj:
                return self._finish(user, "/ai/explain-transactions", masked, pii,
                                    Outcome(INJECTION_MESSAGE, "guardrail", "BLOCKED_PROMPT_INJECTION", details={"patterns": inj}),
                                    self.default_config(), started)
        outcome = self.explain_transactions(user, masked, limit, account_id)
        return self._finish(user, "/ai/explain-transactions", masked, pii, outcome, self.default_config(), started)

    # ------------------------------------------------------------------ routing
    def _guard_and_route(self, user: dict, masked: str, cfg: RunConfig) -> Outcome:
        inj = detect_injection(masked)
        if inj:
            return Outcome(INJECTION_MESSAGE, "guardrail", "BLOCKED_PROMPT_INJECTION", details={"patterns": inj})
        if wants_human(masked):
            return Outcome("", "escalation", "ESCALATED_USER_REQUEST", details={"reason": "customer asked for a human"})
        scope = check_scope(masked)
        if not scope.allowed:
            return Outcome(scope.message, "guardrail", scope.outcome, details={"reason": scope.reason})
        n = transaction_intent(masked)
        if n:
            return self.explain_transactions(user, masked, n, None)
        return self.answer_policy_question(masked, cfg)

    # ------------------------------------------------------------------ RAG
    def retrieve(self, question: str, cfg: RunConfig):
        emb = self.llm.embed([question], purpose="query")
        hits = self.store.search(cfg.collection, emb.vectors[0], cfg.top_k)
        retrieved = [{"document": h.payload.get("document_name"), "page_start": h.payload.get("page_start", 1),
                      "page_end": h.payload.get("page_end", 1), "chunk_id": h.payload.get("chunk_id"),
                      "blob_path": h.payload.get("blob_path"), "score": round(h.score, 4), "text": h.payload.get("text", "")}
                     for h in hits]
        return retrieved, emb.tokens

    def build_context(self, chunks: list[dict], budget: int) -> tuple[str, list[dict]]:
        parts, used, total = [], [], 0
        for c in chunks:
            pages = f"{c['page_start']}" if c["page_start"] == c["page_end"] else f"{c['page_start']}-{c['page_end']}"
            block = f"[document: {c['document']} | page: {pages} | chunk: {c['chunk_id']}]\n{c['text']}"
            t = count_tokens(block)
            if total + t > budget:
                if not used:  # always include the best chunk, truncated to the budget
                    block = truncate_tokens(block, budget)
                    parts.append(block)
                    used.append(c)
                break
            parts.append(block)
            used.append(c)
            total += t
        return "\n\n---\n\n".join(parts), used

    def answer_policy_question(self, question: str, cfg: RunConfig) -> Outcome:
        if not cfg.use_rag:
            return self._model_only(question, cfg)
        retrieved, emb_tokens = self.retrieve(question, cfg)
        top = retrieved[0]["score"] if retrieved else None
        relevant = [r for r in retrieved if r["score"] >= cfg.threshold]
        public_retrieved = [{k: v for k, v in r.items() if k != "text"} for r in retrieved]
        if not relevant:
            # Nothing passes the similarity threshold: answer safely WITHOUT calling the chat model.
            return Outcome(NOT_FOUND, "rag", "NOT_FOUND_BELOW_THRESHOLD", embedding_tokens=emb_tokens,
                           retrieved=public_retrieved, top_score=top, details={"threshold": cfg.threshold})
        template = self.prompts.get("rag-answer", cfg.rag_version)
        context, used = self.build_context(relevant, cfg.max_context_tokens)
        messages = template.messages(context=context, question=question)
        wants_json = template.parameters.get("response_format") == "json_object"
        out = Outcome("", "rag", "ALLOWED_GROUNDED", embedding_tokens=emb_tokens, retrieved=public_retrieved,
                      top_score=top, template=template.ref, model_called=True)
        result = self.llm.chat(messages, temperature=cfg.temperature, top_p=cfg.top_p, max_tokens=cfg.max_tokens,
                               response_format={"type": "json_object"} if wants_json else None, purpose="rag_answer")
        out.prompt_tokens += result.prompt_tokens
        out.completion_tokens += result.completion_tokens
        try:
            parsed = parse_model_json(result.content)
            out.format_valid = True
        except ValueError as first_error:
            out.format_valid = False
            # one repair attempt with an explicit reminder of the schema
            repair = messages + [{"role": "assistant", "content": result.content},
                                 {"role": "user", "content": "Your reply was not valid JSON matching the required schema. Return ONLY the JSON object "
                                                             '{"answer": string, "sources": [{"document": string, "page": integer}], "confidence": number}.'}]
            result = self.llm.chat(repair, temperature=0.0, top_p=1.0, max_tokens=cfg.max_tokens,
                                   response_format={"type": "json_object"}, purpose="rag_answer_repair")
            out.prompt_tokens += result.prompt_tokens
            out.completion_tokens += result.completion_tokens
            try:
                parsed = parse_model_json(result.content)
                out.details["json_repaired"] = True
            except ValueError:
                out.answer, out.guardrail = NOT_FOUND, "BLOCKED_INVALID_MODEL_OUTPUT"
                out.details["validation_error"] = str(first_error)
                return out
        grounded = enforce_grounding(parsed, used)
        out.answer, out.sources, out.confidence, out.guardrail = grounded.answer, grounded.sources, grounded.confidence, grounded.outcome
        if grounded.dropped_sources:
            out.details["dropped_unretrieved_sources"] = grounded.dropped_sources
        return out

    def _model_only(self, question: str, cfg: RunConfig) -> Outcome:
        """E5 baseline only (never used by the API): the same model without retrieved context."""
        template = self.prompts.get("model-only", "1.0")
        result = self.llm.chat(template.messages(question=question), temperature=cfg.temperature, top_p=cfg.top_p,
                               max_tokens=cfg.max_tokens, purpose="experiment_model_only")
        return Outcome(result.content, "model_only", "EXPERIMENT_UNGROUNDED", prompt_tokens=result.prompt_tokens,
                       completion_tokens=result.completion_tokens, template=template.ref, model_called=True)

    # ------------------------------------------------------------------ tool calling
    def explain_transactions(self, user: dict, question: str, limit: int, account_id: int | None) -> Outcome:
        template = self.prompts.get("transaction-explainer", self.settings.prompt_transactions_version)
        hint = f" Use account_id {account_id}." if account_id else ""
        messages = template.messages(question=question + hint, limit=limit)
        executor = ToolExecutor(self.settings, user)
        out = Outcome("", "transaction_explanation", "ALLOWED_OWN_DATA_TOOL", template=template.ref, model_called=True)
        content = ""
        for round_no in range(4):
            result = self.llm.chat(messages, temperature=self.settings.explain_temperature, top_p=self.settings.top_p,
                                   max_tokens=self.settings.explain_max_output_tokens, tools=TOOL_SPECS,
                                   tool_choice="required" if round_no == 0 else "auto", purpose="explain_transactions")
            out.prompt_tokens += result.prompt_tokens
            out.completion_tokens += result.completion_tokens
            if not result.tool_calls:
                content = result.content
                break
            messages.append({"role": "assistant", "content": result.content or None,
                             "tool_calls": [{"id": tc.id, "type": "function",
                                             "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                                            for tc in result.tool_calls]})
            for tc in result.tool_calls:
                tool_result = executor.execute(tc.function.name, tc.function.arguments)
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(tool_result, default=str)})
        out.tool_calls = executor.trace
        if any(t["status"] == "DENIED_NOT_OWNER" for t in executor.trace):
            out.guardrail = "BLOCKED_TOOL_NOT_OWNER"
            out.answer = "I can only explain transactions on accounts that belong to you, so I didn't retrieve that account."
            return out
        if not any(t["status"] == "OK" and t["tool"] == "get_recent_transactions" for t in executor.trace):
            out.guardrail = "NO_TRANSACTION_DATA"
            out.answer = content or "I couldn't retrieve your transactions right now. Please make sure you have an account with activity."
            return out
        out.answer = content or "I retrieved your transactions but could not produce an explanation. Please try again."
        out.confidence = 0.9
        return out

    # ------------------------------------------------------------------ finish: output checks + escalation + audit
    def _finish(self, user: dict, endpoint: str, masked_q: str, pii: list[str], out: Outcome, cfg: RunConfig, started: float) -> dict:
        answer, out_pii = sanitise_output(out.answer) if out.answer else ("", [])
        if out_pii:
            out.details["output_pii_masked"] = out_pii
        escalated = False
        if out.guardrail == "ESCALATED_USER_REQUEST":
            out.escalation_ticket = self.audit.escalate(user["user_id"], "customer requested a human", masked_q)
            answer = (f"I've passed your request to a member of our customer care team (ticket {out.escalation_ticket}). "
                      "Someone will contact you within one business day. You can also call 1800-000-0000.")
            escalated = True
        elif out.mode == "rag" and out.guardrail == "ALLOWED_GROUNDED" and out.confidence < self.settings.escalation_confidence:
            out.escalation_ticket = self.audit.escalate(user["user_id"], f"low confidence {out.confidence:.2f}", masked_q)
            answer = (f"{answer}\n\nI'm not fully confident in this answer, so I've asked a colleague to review it "
                      f"(ticket {out.escalation_ticket}).")
            out.guardrail = "ESCALATED_LOW_CONFIDENCE"
            escalated = True
        cost = estimate_cost(out.prompt_tokens, out.completion_tokens, out.embedding_tokens, self.settings)
        latency = round((time.perf_counter() - started) * 1000, 1)
        params = {"temperature": self.settings.explain_temperature if out.mode == "transaction_explanation" else cfg.temperature,
                  "top_p": cfg.top_p, "max_tokens": cfg.max_tokens, "top_k": cfg.top_k, "similarity_threshold": cfg.threshold}
        audit_id = self.audit.record(
            user_id=user["user_id"], endpoint=endpoint, mode=out.mode, prompt_template=out.template,
            model_deployment=self.settings.azure_openai_chat_deployment if out.model_called else None,
            embedding_deployment=self.settings.azure_openai_embedding_deployment if out.embedding_tokens else None,
            masked_question=masked_q, pii_types=pii, prompt_tokens=out.prompt_tokens, completion_tokens=out.completion_tokens,
            total_tokens=out.total_tokens, embedding_tokens=out.embedding_tokens, estimated_cost_usd=cost, latency_ms=latency,
            retrieved_sources=[{k: r[k] for k in ("document", "page_start", "chunk_id", "score")} for r in out.retrieved],
            top_score=out.top_score, tool_calls=out.tool_calls, guardrail_outcome=out.guardrail,
            guardrail_details={**out.details, "input_pii_masked": pii, "escalation_ticket": out.escalation_ticket},
            confidence=out.confidence, escalated=escalated, parameters=params)
        return {
            "answer": answer,
            "sources": out.sources,
            "confidence": round(out.confidence, 2),
            "mode": out.mode,
            "guardrail": {"outcome": out.guardrail, "input_pii_masked": pii, "masked_question": masked_q,
                          "details": out.details},
            "tool_calls": out.tool_calls,
            "retrieval": {"top_k": cfg.top_k, "threshold": cfg.threshold, "top_score": out.top_score,
                          "chunks": [{k: r[k] for k in ("document", "page_start", "page_end", "chunk_id", "score")} for r in out.retrieved]}
                         if out.mode == "rag" else None,
            "usage": {"prompt_tokens": out.prompt_tokens, "completion_tokens": out.completion_tokens,
                      "total_tokens": out.total_tokens, "embedding_tokens": out.embedding_tokens, "estimated_cost_usd": cost},
            "model": {"chat_deployment": self.settings.azure_openai_chat_deployment if out.model_called else None,
                      "prompt_template": out.template, "parameters": params},
            "escalation": {"ticket": out.escalation_ticket} if escalated else None,
            "latency_ms": latency,
            "audit_id": audit_id,
            "correlation_id": correlation_id_var.get(),
            "disclaimer": DISCLAIMER,
        }

    def handle_llm_error(self, user: dict, endpoint: str, question: str, exc: LLMError) -> dict:
        masked, pii = mask_pii(question)
        if isinstance(exc, LLMContentFiltered):
            out = Outcome(CONTENT_FILTER_MESSAGE, "guardrail", exc.outcome, details={"stage": exc.stage, "categories": exc.categories})
        else:
            out = Outcome("The AI assistant is temporarily unavailable. Please try again in a moment.", "error", exc.outcome,
                          details={"error": str(exc)})
        log_event("ai_model_error", outcome=exc.outcome, error=str(exc))
        return self._finish(user, endpoint, masked, pii, out, self.default_config(), time.perf_counter())
