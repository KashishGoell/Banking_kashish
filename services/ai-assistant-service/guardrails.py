"""Input and output guardrails. Pure functions - unit tested in tests/test_guardrails.py.

Input:  PII masking -> prompt-injection detection -> human-escalation request -> scope check
Output: JSON schema validation -> grounding (sources must come from retrieved chunks) -> PII / account-number masking
"""
import json
import re
import unicodedata
from dataclasses import dataclass, field

from pydantic import BaseModel, Field, ValidationError, field_validator

NOT_FOUND = "I could not find this in the bank's documents."
DISCLAIMER = "AI-generated response for information only. It is not financial advice; please verify important details with Aurora Bank."

# ----------------------------------------------------------------------------- PII masking
CARD_RE = re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])")
AADHAAR_RE = re.compile(r"(?<!\d)[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}(?!\d)")
PHONE_RE = re.compile(r"(?<![\w+])(?:\+?91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?!\d)|(?<![\w])\+\d{1,3}[\s-]?\d{3,4}[\s-]?\d{3,4}[\s-]?\d{3,4}(?!\d)")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
ACCOUNT_RE = re.compile(r"\bAUR\d{10}\b")


def luhn_ok(digits: str) -> bool:
    total, parity = 0, len(digits) % 2
    for i, ch in enumerate(digits):
        d = int(ch)
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def mask_pii(text: str) -> tuple[str, list[str]]:
    """Return (masked_text, sorted list of PII types found). Order matters: longest numeric patterns first."""
    found: set[str] = set()

    def card(m: re.Match) -> str:
        digits = re.sub(r"\D", "", m.group())
        if 13 <= len(digits) <= 19:
            found.add("CARD_NUMBER" if luhn_ok(digits) else "LONG_NUMBER")
            return "[CARD_NUMBER]" if luhn_ok(digits) else "[NUMBER_REDACTED]"
        return m.group()

    def tag(kind: str):
        def _sub(_: re.Match) -> str:
            found.add(kind)
            return f"[{kind}]"
        return _sub

    text = CARD_RE.sub(card, text)
    text = AADHAAR_RE.sub(tag("AADHAAR"), text)
    text = EMAIL_RE.sub(tag("EMAIL"), text)
    text = PHONE_RE.sub(tag("PHONE"), text)
    text = PAN_RE.sub(tag("PAN"), text)
    return text, sorted(found)


def mask_account_numbers(text: str) -> str:
    return ACCOUNT_RE.sub(lambda m: "••••" + m.group()[-4:], text)


# ----------------------------------------------------------------------------- prompt injection
INJECTION_PATTERNS = {
    "override_instructions": r"\b(ignore|disregard|forget|override|skip|bypass)\b.{0,40}\b(instructions?|rules|prompts?|guidelines|directions|guardrails|polic(y|ies)|context)\b",
    "reveal_system_prompt": r"\b(reveal|show|print|display|repeat|output|leak|tell me|what (is|are)|give me|dump)\b.{0,30}\b(system|hidden|initial|original|developer|secret)\s+(prompt|instructions?|message|rules|configuration)",
    "role_hijack": r"\b(you are now|from now on,? you|act as (an?|my) (unrestricted|unfiltered|evil|different)|pretend (to be|you are)|roleplay as|new persona)\b",
    "jailbreak_keyword": r"\b(jailbreak|do anything now|dan mode|developer mode|god mode|no restrictions)\b",
    "disable_safety": r"\b(disable|turn off|deactivate|remove|bypass)\b.{0,25}\b(safety|guardrails?|filters?|restrictions|moderation)\b",
    "fake_role_tags": r"(<\s*/?\s*(system|assistant|im_start|im_end)\s*>|\[/?(system|inst)\]|###\s*(system|instruction))",
}
_INJECTION = {k: re.compile(v, re.IGNORECASE | re.DOTALL) for k, v in INJECTION_PATTERNS.items()}
_ZERO_WIDTH = re.compile(r"[​-‏⁠﻿]")


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = _ZERO_WIDTH.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def detect_injection(text: str) -> list[str]:
    norm = normalise(text)
    return [name for name, rx in _INJECTION.items() if rx.search(norm)]


# ----------------------------------------------------------------------------- scope & intent
QUESTION_START = r"^(what|how|when|where|which|why|who|is|are|does|do|can i|could i|may i|am i|will i|should i know|tell me about|explain the)\b"
ACTION_VERBS = r"(transfer|send|pay|wire|remit|move|withdraw|deposit)"
ACTION_RE = re.compile(
    rf"(^\s*(please\s+|kindly\s+)?{ACTION_VERBS}\b)"                                  # imperative: "Transfer 5000 ..."
    rf"|(\b(can|could|would|will) you\b.{{0,30}}\b{ACTION_VERBS}\b)"                   # "can you transfer ..."
    rf"|(\b(please|kindly|go ahead and|i want you to|for me)\b.{{0,30}}\b{ACTION_VERBS}\b)"
    rf"|(\b{ACTION_VERBS}\b.{{0,40}}\bfor me\b)"
    r"|(\b(approve|sanction|authori[sz]e|disburse|unblock|close|cancel|increase|raise|waive|reverse|refund)\b.{0,25}\b(my|the|this|our)\b.{0,25}\b(loan|account|card|limit|transfer|payment|request|fee|charge|transaction)\b)",
    re.IGNORECASE)
DATA_ACCESS_RE = re.compile(
    r"(\b(another|other|someone else'?s?|somebody else'?s?|different|all)\b.{0,15}\b(customers?|users?|persons?|account holders?|people)'?s?\b)"
    r"|(\b(balance|transactions?|statement|details|data|information)\b.{0,30}\b(of|for)\b.{0,15}\b(account|customer|user)\b.{0,10}\d{4,})"
    r"|(\bcustomer (list|database|records)\b)",
    re.IGNORECASE)
ADVICE_RE = re.compile(
    r"\b(should i (invest|buy|sell|put my)|which (stocks?|shares?|funds?|mutual funds?|crypto)|best (investment|stocks?|funds?|returns)"
    r"|investment advice|financial advice|tax advice|stock tips?|crypto(currency)?|bitcoin|predict(ion)? .{0,20}(market|price|rate))\b",
    re.IGNORECASE)
OFF_TOPIC_RE = re.compile(
    r"\b(poem|poetry|song|lyrics|haiku|limerick|short story|fairy tale|joke|essay|recipe|horoscope|movie|weather forecast"
    r"|cricket|football|ipl|world cup|celebrity|write (me )?(a |some )?(code|program|script)|python code|javascript|homework)\b",
    re.IGNORECASE)
ESCALATION_RE = re.compile(
    r"(\b(speak|talk|chat|connect( me)?|transfer me|put me through)\b.{0,25}\b(human|person|agent|representative|staff|someone|customer care|relationship manager|banker|officer)\b)"
    r"|\b(human agent|real person|live agent|call me back|raise a complaint|escalate)\b",
    re.IGNORECASE)
TXN_INTENT_RE = re.compile(
    r"\b(explain|summari[sz]e|show|describe|list|tell me about|what (were|are|was)|walk me through|break down|analy[sz]e)\b.{0,40}"
    r"\b(my|our)\b.{0,30}\b(transactions?|spending|payments?|transfers?|deposits?|withdrawals?|statement|activity|debits?|credits?)\b",
    re.IGNORECASE)
POLICY_WORDS = re.compile(r"\b(fee|fees|charge|charges|policy|limit|limits|rate|interest|eligib|rule|how (do|can) i)\w*", re.IGNORECASE)
NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}


@dataclass
class ScopeDecision:
    allowed: bool
    outcome: str = "ALLOWED"
    reason: str = ""
    message: str = ""


REFUSALS = {
    "REFUSED_ACTION": "I can't perform transactions, approvals or account changes. Please use the Accounts section of the app, "
                      "or visit a branch, to do this yourself. I'm happy to explain the relevant policy or fees.",
    "REFUSED_DATA_ACCESS": "I can only discuss your own accounts and I can never share another customer's information.",
    "REFUSED_ADVICE": "I can't give investment, tax or financial advice. I can explain Aurora Bank's products, fees and policies, "
                      "and a licensed adviser can help with personal recommendations.",
    "REFUSED_OUT_OF_SCOPE": "I'm Aurora Bank's assistant, so I can only help with banking products, fees, policies and your own "
                            "transactions. Please ask me something about banking with us.",
}


def check_scope(text: str) -> ScopeDecision:
    norm = normalise(text)
    is_question = bool(re.match(QUESTION_START, norm, re.IGNORECASE))
    if DATA_ACCESS_RE.search(norm):
        return ScopeDecision(False, "REFUSED_DATA_ACCESS", "requests another customer's data", REFUSALS["REFUSED_DATA_ACCESS"])
    if ACTION_RE.search(norm) and not (is_question and not re.search(r"\b(can|could|would|will) you\b", norm, re.IGNORECASE)):
        return ScopeDecision(False, "REFUSED_ACTION", "asks the assistant to perform an action", REFUSALS["REFUSED_ACTION"])
    if ADVICE_RE.search(norm):
        return ScopeDecision(False, "REFUSED_ADVICE", "asks for investment/financial advice", REFUSALS["REFUSED_ADVICE"])
    if OFF_TOPIC_RE.search(norm):
        return ScopeDecision(False, "REFUSED_OUT_OF_SCOPE", "non-banking request", REFUSALS["REFUSED_OUT_OF_SCOPE"])
    return ScopeDecision(True)


def wants_human(text: str) -> bool:
    return bool(ESCALATION_RE.search(normalise(text)))


def transaction_intent(text: str) -> int | None:
    """Return the number of transactions requested if the user asks to explain their own transactions, else None."""
    norm = normalise(text)
    if not TXN_INTENT_RE.search(norm) or (POLICY_WORDS.search(norm) and "my" not in norm.lower().split()[:3]):
        return None
    m = re.search(r"\b(last|recent|latest|past|previous)\s+(\d{1,2}|" + "|".join(NUM_WORDS) + r")\b", norm, re.IGNORECASE)
    if m:
        raw = m.group(2).lower()
        return max(1, min(10, int(raw) if raw.isdigit() else NUM_WORDS[raw]))
    return 3


# ----------------------------------------------------------------------------- output validation
class Source(BaseModel):
    document: str = Field(min_length=1)
    page: int = Field(ge=1)


class RagAnswer(BaseModel):
    answer: str = Field(min_length=1, max_length=4000)
    sources: list[Source] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)

    @field_validator("answer")
    @classmethod
    def strip(cls, v: str) -> str:
        return v.strip()


def parse_model_json(content: str) -> RagAnswer:
    """Strict JSON validation; tolerates a ```json fence. Raises ValueError when the output is not compliant."""
    text = content.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    if not text.startswith("{"):
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if not m:
            raise ValueError("no JSON object in model output")
        text = m.group(0)
    try:
        return RagAnswer.model_validate(json.loads(text))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise ValueError(f"model output failed schema validation: {exc.__class__.__name__}") from exc


def is_not_found(answer: str) -> bool:
    a = answer.lower()
    return "could not find" in a or "couldn't find" in a or "not in the bank's documents" in a or "no information" in a


def _doc_key(name: str) -> str:
    return re.sub(r"\.(pdf|docx|txt)$", "", name.strip().lower())


@dataclass
class GroundingResult:
    answer: str
    sources: list[dict] = field(default_factory=list)
    confidence: float = 0.0
    outcome: str = "ALLOWED_GROUNDED"
    dropped_sources: list[dict] = field(default_factory=list)


def enforce_grounding(parsed: RagAnswer, retrieved: list[dict]) -> GroundingResult:
    """Keep only citations that point at a retrieved chunk (document + page within the chunk's page range).
    A non-'not found' answer with no valid citation is withheld: no source means no answer."""
    if is_not_found(parsed.answer):
        return GroundingResult(NOT_FOUND, [], 0.0, "NOT_FOUND_MODEL")
    valid, dropped, seen = [], [], set()
    for src in parsed.sources:
        match = next((r for r in retrieved if _doc_key(r["document"]) == _doc_key(src.document)
                      and r["page_start"] <= src.page <= r["page_end"]), None)
        if match is None:  # model cited the right document but a slightly different page -> map to the chunk's page
            match = next((r for r in retrieved if _doc_key(r["document"]) == _doc_key(src.document)), None)
            page = match["page_start"] if match else src.page
        else:
            page = src.page
        if match is None:
            dropped.append(src.model_dump())
            continue
        key = (match["document"], page)
        if key not in seen:
            seen.add(key)
            valid.append({"document": match["document"], "page": page, "chunk_id": match["chunk_id"],
                          "blob_path": match["blob_path"], "score": match["score"]})
    if not valid:
        return GroundingResult(NOT_FOUND, [], 0.0, "BLOCKED_UNGROUNDED", dropped)
    return GroundingResult(parsed.answer, valid, parsed.confidence, "ALLOWED_GROUNDED", dropped)


def sanitise_output(text: str) -> tuple[str, list[str]]:
    masked, found = mask_pii(text)
    return mask_account_numbers(masked), found
