"""Chunking, JSON validation and grounding enforcement."""
import pytest

from chunking import chunk_pages
from extract import extract_txt
from guardrails import NOT_FOUND, RagAnswer, Source, enforce_grounding, parse_model_json
from prompts import PromptRegistry
from tokens import count_tokens

PAGES = [(1, " ".join(f"Sentence number {i} about savings accounts and minimum balances." for i in range(60))),
         (2, " ".join(f"Page two sentence {i} explains debit card fees in detail." for i in range(60)))]


def test_chunks_respect_size_and_overlap():
    chunks = chunk_pages(PAGES, chunk_size=120, overlap=30)
    assert len(chunks) > 4
    assert all(c.tokens <= 120 for c in chunks)
    # consecutive chunks share text (overlap)
    assert any(chunks[i].text.split(". ")[-1][:20] in chunks[i + 1].text for i in range(len(chunks) - 1))
    # page metadata is tracked, including chunks that span two pages
    assert chunks[0].page_start == 1 and chunks[-1].page_end == 2
    assert any(c.page_start == 1 and c.page_end == 2 for c in chunks)


def test_bigger_chunks_mean_fewer_chunks():
    assert len(chunk_pages(PAGES, 300, 40)) < len(chunk_pages(PAGES, 100, 20))


def test_invalid_overlap_rejected():
    with pytest.raises(ValueError):
        chunk_pages(PAGES, 100, 100)


def test_txt_page_markers():
    pages = extract_txt(b"Title\n\nIntro text\n\n--- Page 2 ---\n\nSecond page\n\n--- Page 3 ---\n\nThird")
    assert [p for p, _ in pages] == [1, 2, 3] and pages[1][1] == "Second page"


def test_parse_model_json_valid_and_fenced():
    assert parse_model_json('{"answer":"x","sources":[{"document":"a.pdf","page":1}],"confidence":0.9}').confidence == 0.9
    assert parse_model_json('```json\n{"answer":"x","sources":[],"confidence":0.1}\n```').answer == "x"


@pytest.mark.parametrize("bad", ['not json', '{"answer":"x"}', '{"answer":"x","sources":[],"confidence":7}', '{"answer":"","sources":[],"confidence":0.5}'])
def test_parse_model_json_rejects_noncompliant(bad):
    with pytest.raises(ValueError):
        parse_model_json(bad)


RETRIEVED = [{"document": "fees-and-charges-schedule.pdf", "page_start": 2, "page_end": 2, "chunk_id": "fees#c003", "blob_path": "bank-policies/fees-and-charges-schedule.pdf", "score": 0.61}]


def test_grounding_keeps_retrieved_sources():
    r = enforce_grounding(RagAnswer(answer="3.5% markup", sources=[Source(document="fees-and-charges-schedule.pdf", page=2)], confidence=0.9), RETRIEVED)
    assert r.outcome == "ALLOWED_GROUNDED" and r.sources[0]["chunk_id"] == "fees#c003"


def test_grounding_matches_document_name_without_extension():
    r = enforce_grounding(RagAnswer(answer="3.5%", sources=[Source(document="Fees-and-charges-schedule", page=2)], confidence=0.9), RETRIEVED)
    assert r.outcome == "ALLOWED_GROUNDED"


def test_no_source_means_no_answer():
    r = enforce_grounding(RagAnswer(answer="The fee is 2%", sources=[], confidence=0.9), RETRIEVED)
    assert r.outcome == "BLOCKED_UNGROUNDED" and r.answer == NOT_FOUND


def test_hallucinated_source_is_dropped():
    r = enforce_grounding(RagAnswer(answer="x", sources=[Source(document="made-up.pdf", page=9)], confidence=0.9), RETRIEVED)
    assert r.outcome == "BLOCKED_UNGROUNDED" and r.dropped_sources


def test_model_not_found_is_normalised():
    r = enforce_grounding(RagAnswer(answer="I could not find this in the bank's documents.", sources=[], confidence=0), RETRIEVED)
    assert r.outcome == "NOT_FOUND_MODEL"


def test_prompt_templates_are_versioned_and_complete():
    reg = PromptRegistry("/app/prompts")
    active = reg.get("rag-answer", "3.0")
    assert active.few_shot, "production template must include few-shot examples"
    for part in ("ROLE", "SCOPE", "GROUNDING", "REFUSALS", "TONE", "OUTPUT FORMAT", "answer only from the provided context"):
        assert part.lower() in active.system.lower()
    assert {t["version"] for t in reg.catalog() if t["id"] == "rag-answer"} == {"1.0", "2.0", "3.0"}
    msgs = active.messages(context="CTX", question="Q?")
    assert msgs[0]["role"] == "system" and "CTX" in msgs[-1]["content"] and "Q?" in msgs[-1]["content"]


def test_token_counter():
    assert count_tokens("hello world") == 2
