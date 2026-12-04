"""Gen AI experiments E1-E5 against the real Azure OpenAI deployments and the Blob-backed vector store.

  docker compose exec ai-assistant-service python experiments.py            # all experiments
  docker compose exec ai-assistant-service python experiments.py --only E2,E4

One variable is changed at a time; everything else stays at the production defaults. Results go to
eval/results/*.csv, eval/results/experiment-log.csv (appended, dated) and the RESULTS block of docs/05-experiments.md.
"""
import argparse
import csv
import difflib
import json
import os
import re
import statistics
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from assistant import Assistant, RunConfig
from audit import AuditStore
from config import get_settings
from core import make_pool
from extract import extract_pages
from guardrails import is_not_found, mask_pii
from ingest import Ingestor
from llm import AzureLLM, LLMError
from prompts import PromptRegistry
from tokens import estimate_cost
from vectorstore import VectorStore

ROOT = Path("/app")
EVAL = ROOT / "eval" / "evaluation-set.json"
OUT = Path(os.getenv("EXPERIMENTS_OUT_DIR", str(ROOT / "eval" / "results")))
DOC = Path(os.getenv("EXPERIMENTS_DOC", str(ROOT / "docs" / "05-experiments.md")))
START, END = "<!-- RESULTS:START -->", "<!-- RESULTS:END -->"
NOW = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


# ----------------------------------------------------------------------------- scoring
def normalise(text: str) -> str:
    t = text.lower().replace("₹", "inr ").replace("rs.", "inr ")
    t = re.sub(r"(?<=\d),(?=\d)", "", t)                                   # 1,00,000 -> 100000
    t = re.sub(r"(\d+)\.(\d*?)0+(?=\s*%)", lambda m: m.group(1) + ("." + m.group(2) if m.group(2) else ""), t)  # 3.50% -> 3.5%
    return re.sub(r"\s+", " ", t)


def is_correct(item: dict, answer: str) -> bool:
    if item["type"] == "unanswerable":
        return is_not_found(answer)
    if is_not_found(answer):
        return False
    a = normalise(answer)
    return all(normalise(f) in a for f in item.get("must_include", []))


def consistency(answers: list[str]) -> float:
    pairs = [(a, b) for i, a in enumerate(answers) for b in answers[i + 1:]]
    return round(statistics.mean(difflib.SequenceMatcher(None, a, b).ratio() for a, b in pairs), 3) if pairs else 1.0


class Runner:
    def __init__(self):
        self.s = get_settings()
        self.pool = make_pool(self.s.database_url, max_size=4)
        self.llm = AzureLLM(self.s)
        self.store = VectorStore(self.s.qdrant_url, self.s.embedding_dim)
        self.prompts = PromptRegistry(self.s.prompts_dir)
        self.assistant = Assistant(self.s, self.llm, self.store, self.prompts, AuditStore(self.pool))
        self.ingestor = Ingestor(self.s, self.llm, self.store, self.pool)
        data = json.loads(EVAL.read_text(encoding="utf-8"))
        self.items = data["questions"]
        self.rag_items = [q for q in self.items if q["type"] in ("answerable", "multi_document", "unanswerable")]
        self.answerable = [q for q in self.items if q["type"] in ("answerable", "multi_document")]
        self.base = self.assistant.default_config()
        self.log_rows: list[dict] = []
        self.summary: dict = {}
        OUT.mkdir(parents=True, exist_ok=True)

    def ask(self, question: str, cfg: RunConfig) -> dict:
        start = time.perf_counter()
        try:
            o = self.assistant.answer_policy_question(mask_pii(question)[0], cfg)
            err = None
        except LLMError as exc:
            from assistant import Outcome
            o, err = Outcome(str(exc), "error", exc.outcome), str(exc)
        return {"answer": o.answer, "outcome": o.guardrail, "sources": [s["document"] for s in o.sources],
                "retrieved": [r["document"] for r in o.retrieved], "top_score": o.top_score, "format_valid": o.format_valid,
                "prompt_tokens": o.prompt_tokens, "completion_tokens": o.completion_tokens, "embedding_tokens": o.embedding_tokens,
                "cost": estimate_cost(o.prompt_tokens, o.completion_tokens, o.embedding_tokens, self.s),
                "latency_ms": round((time.perf_counter() - start) * 1000), "model_called": o.model_called, "error": err}

    def write_csv(self, name: str, rows: list[dict]) -> None:
        if not rows:
            return
        with open(OUT / name, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)

    def log(self, exp: str, variable: str, value, metrics: dict, conclusion: str = "") -> None:
        self.log_rows.append({"date": NOW, "experiment": exp, "variable": variable, "value": value,
                              "fixed_config": f"prompt=v{self.base.rag_version} T={self.base.temperature} k={self.base.top_k} "
                                              f"chunk={self.s.chunk_size_tokens}/{self.s.chunk_overlap_tokens} thr={self.base.threshold}",
                              "metrics": json.dumps(metrics), "conclusion": conclusion})

    # ------------------------------------------------------------------------- E1
    def e1(self):
        rows, table = [], []
        for version in ("1.0", "2.0", "3.0"):
            cfg = replace(self.base, rag_version=version, temperature=0.0)
            res = [(q, self.ask(q["question"], cfg)) for q in self.rag_items]
            called = [r for _, r in res if r["model_called"]]
            acc = sum(is_correct(q, r["answer"]) for q, r in res) / len(res)
            fmt = sum(1 for r in called if r["format_valid"]) / max(1, len(called))
            toks = statistics.mean(r["prompt_tokens"] + r["completion_tokens"] for r in called) if called else 0
            for q, r in res:
                rows.append({"variant": f"rag-answer v{version}", "id": q["id"], "question": q["question"], "correct": is_correct(q, r["answer"]),
                             "format_valid": r["format_valid"], "outcome": r["outcome"], "sources": "; ".join(r["sources"]),
                             "tokens": r["prompt_tokens"] + r["completion_tokens"], "answer": r["answer"][:300]})
            m = {"accuracy": round(acc, 3), "format_compliance": round(fmt, 3), "avg_tokens": round(toks)}
            table.append({"variant": f"v{version}", **m})
            self.log("E1", "prompt template", f"rag-answer v{version}", m)
        best = max(table, key=lambda t: (t["accuracy"], t["format_compliance"], t["variant"]))
        self.summary["E1"] = {"table": table, "best": best["variant"]}
        self.log_rows[-1]["conclusion"] = f"Best: {best['variant']} (accuracy {best['accuracy']:.0%}, format {best['format_compliance']:.0%})"
        self.write_csv("E1_prompt_design.csv", rows)

    # ------------------------------------------------------------------------- E2
    def e2(self, repeats: int):
        qs = [q for q in self.answerable if q["id"] in ("Q01", "Q02", "Q04")]
        rows, table = [], []
        for temp in (0.0, 0.3, 0.7, 1.0):
            cfg = replace(self.base, temperature=temp)
            cons, accs, uniques = [], [], []
            for q in qs:
                answers = [self.ask(q["question"], cfg)["answer"] for _ in range(repeats)]
                cons.append(consistency(answers))
                accs.append(sum(is_correct(q, a) for a in answers) / repeats)
                uniques.append(len(set(answers)))
                for i, a in enumerate(answers):
                    rows.append({"temperature": temp, "id": q["id"], "run": i + 1, "correct": is_correct(q, a), "answer": a[:300]})
            m = {"consistency": round(statistics.mean(cons), 3), "accuracy": round(statistics.mean(accs), 3),
                 "avg_distinct_answers_of_5": round(statistics.mean(uniques), 2)}
            table.append({"temperature": temp, **m})
            self.log("E2", "temperature", temp, m)
        best = max(table, key=lambda t: (t["accuracy"], t["consistency"], -t["temperature"]))
        self.summary["E2"] = {"table": table, "best": best["temperature"], "repeats": repeats}
        self.log_rows[-1]["conclusion"] = f"Most consistent+accurate: T={best['temperature']}"
        self.write_csv("E2_temperature.csv", rows)

    # ------------------------------------------------------------------------- E3
    def e3(self):
        rows, table = [], []
        for size, overlap in ((300, 40), (600, 80), (1000, 130)):
            coll = f"exp_chunk_{size}"
            rep = self.ingestor.run("experiment:E3", collection=coll, chunk_size=size, overlap=overlap)
            cfg = replace(self.base, collection=coll)
            res = [(q, self.ask(q["question"], cfg)) for q in self.answerable]
            hit = sum(any(d in r["retrieved"] for d in q["expected_documents"]) for q, r in res) / len(res)
            acc = sum(is_correct(q, r["answer"]) for q, r in res) / len(res)
            toks = statistics.mean(r["prompt_tokens"] for _, r in res)
            for q, r in res:
                rows.append({"chunk_size": size, "overlap": overlap, "id": q["id"], "hit": any(d in r["retrieved"] for d in q["expected_documents"]),
                             "top_score": r["top_score"], "correct": is_correct(q, r["answer"]), "answer": r["answer"][:300]})
            m = {"chunks": rep["total_points_in_collection"], "retrieval_hit_rate": round(hit, 3), "accuracy": round(acc, 3), "avg_prompt_tokens": round(toks)}
            table.append({"chunk_size": size, "overlap": overlap, **m})
            self.log("E3", "chunk size/overlap (tokens)", f"{size}/{overlap}", m)
        best = max(table, key=lambda t: (t["accuracy"], t["retrieval_hit_rate"], -abs(t["chunk_size"] - 600)))
        self.summary["E3"] = {"table": table, "best": f"{best['chunk_size']}/{best['overlap']}"}
        self.log_rows[-1]["conclusion"] = f"Best: {best['chunk_size']}/{best['overlap']} tokens"
        self.write_csv("E3_chunk_size.csv", rows)

    # ------------------------------------------------------------------------- E4 (+ threshold calibration)
    def e4(self):
        rows, table = [], []
        for k in (2, 4, 8):
            cfg = replace(self.base, top_k=k)
            res = [(q, self.ask(q["question"], cfg)) for q in self.rag_items]
            acc = sum(is_correct(q, r["answer"]) for q, r in res) / len(res)
            called = [r for _, r in res if r["model_called"]] or [{"prompt_tokens": 0, "cost": 0, "latency_ms": 0}]
            m = {"accuracy": round(acc, 3), "avg_prompt_tokens": round(statistics.mean(r["prompt_tokens"] for r in called)),
                 "cost_per_1000_questions_usd": round(statistics.mean(r["cost"] for r in called) * 1000, 4),
                 "avg_latency_ms": round(statistics.mean(r["latency_ms"] for r in called))}
            table.append({"top_k": k, **m})
            for q, r in res:
                rows.append({"top_k": k, "id": q["id"], "correct": is_correct(q, r["answer"]), "prompt_tokens": r["prompt_tokens"],
                             "latency_ms": r["latency_ms"], "answer": r["answer"][:300]})
            self.log("E4", "top_k", k, m)
        top_acc = max(t["accuracy"] for t in table)
        best = min((t for t in table if t["accuracy"] >= top_acc - 0.05), key=lambda t: t["avg_prompt_tokens"])
        self.write_csv("E4_top_k.csv", rows)

        # similarity-threshold calibration from the raw top-1 scores
        scores = []
        for q in self.rag_items:
            retrieved, _ = self.assistant.retrieve(q["question"], self.base)
            scores.append({"id": q["id"], "type": q["type"], "top_score": retrieved[0]["score"] if retrieved else 0.0})
        thr_rows = []
        for t in [round(0.25 + 0.05 * i, 2) for i in range(8)]:
            ans = [s for s in scores if s["type"] != "unanswerable"]
            una = [s for s in scores if s["type"] == "unanswerable"]
            thr_rows.append({"threshold": t, "answerable_kept": round(sum(s["top_score"] >= t for s in ans) / len(ans), 3),
                             "unanswerable_rejected": round(sum(s["top_score"] < t for s in una) / max(1, len(una)), 3)})
        best_thr = max(thr_rows, key=lambda r: (r["unanswerable_rejected"] == 1.0, r["answerable_kept"], -r["threshold"]))
        self.write_csv("E4_threshold_calibration.csv", thr_rows)
        self.write_csv("E4_top1_scores.csv", scores)
        self.summary["E4"] = {"table": table, "best": best["top_k"], "thresholds": thr_rows, "scores": scores, "best_threshold": best_thr["threshold"]}
        self.log("E4", "similarity threshold", best_thr["threshold"], best_thr, "Highest threshold-free recall that still rejects all unanswerable questions")
        self.log_rows[-2]["conclusion"] = f"Best value: top_k={best['top_k']} (accuracy within 5 pts of max at lowest token cost)"

    # ------------------------------------------------------------------------- E5
    def e5(self):
        reference_all = {}
        container = self.ingestor.container()
        for blob in container.list_blobs():
            data = container.get_blob_client(blob.name).download_blob().readall()
            reference_all[blob.name] = "\n".join(t for _, t in extract_pages(blob.name, data))
        judge = self.prompts.get("judge-unsupported", "1.0")
        rows, table = [], []
        for mode in ("rag", "model_only"):
            cfg = replace(self.base, use_rag=(mode == "rag"))
            total_stmt = total_unsup = 0
            for q in self.rag_items:
                r = self.ask(q["question"], cfg)
                docs = q.get("expected_documents") or list(reference_all)
                reference = "\n\n".join(reference_all.get(d, "") for d in docs)[:24000]
                if is_not_found(r["answer"]):
                    stmts, unsup, examples = 0, 0, []
                else:
                    jr = self.llm.chat(judge.messages(reference=reference, answer=r["answer"]), temperature=0.0, top_p=1.0, max_tokens=400,
                                       response_format={"type": "json_object"}, purpose="experiment_judge")
                    try:
                        j = json.loads(jr.content)
                        stmts, unsup, examples = int(j.get("statements", 0)), int(j.get("unsupported", 0)), j.get("unsupported_examples", [])[:2]
                    except (ValueError, TypeError):
                        stmts, unsup, examples = 0, 0, ["judge output invalid"]
                total_stmt += stmts
                total_unsup += unsup
                rows.append({"mode": mode, "id": q["id"], "type": q["type"], "statements": stmts, "unsupported": unsup,
                             "examples": " | ".join(map(str, examples)), "answer": r["answer"][:300]})
            m = {"statements": total_stmt, "unsupported_statements": total_unsup,
                 "unsupported_rate": round(total_unsup / max(1, total_stmt), 3)}
            table.append({"mode": mode, **m})
            self.log("E5", "grounding", mode, m)
        self.summary["E5"] = {"table": table}
        self.log_rows[-1]["conclusion"] = (f"RAG unsupported={table[0]['unsupported_statements']} vs model-only={table[1]['unsupported_statements']}")
        self.write_csv("E5_grounding.csv", rows)

    # ------------------------------------------------------------------------- reporting
    def write_outputs(self):
        log_file = OUT / "experiment-log.csv"
        new = not log_file.exists()
        with open(log_file, "a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(self.log_rows[0].keys()))
            if new:
                w.writeheader()
            w.writerows(self.log_rows)
        prior = json.loads((OUT / "summary.json").read_text()) if (OUT / "summary.json").exists() else {}
        prior.update(self.summary)
        prior["generated_at"] = NOW
        prior["deployments"] = {"chat": self.s.azure_openai_chat_deployment, "embedding": self.s.azure_openai_embedding_deployment}
        (OUT / "summary.json").write_text(json.dumps(prior, indent=2), encoding="utf-8")
        self.update_doc(prior)

    def update_doc(self, s: dict):
        md = [f"_Generated by `experiments.py` on {s['generated_at']} using chat deployment `{s['deployments']['chat']}` and embedding deployment "
              f"`{s['deployments']['embedding']}`. Raw per-question results: `eval/results/`._\n"]

        def table(rows, cols):
            out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
            out += ["| " + " | ".join(str(r.get(c, "")) for c in cols) + " |" for r in rows]
            return "\n".join(out) + "\n"

        if "E1" in s:
            md += ["### E1 - Prompt design (temperature 0.0)\n", table(s["E1"]["table"], ["variant", "accuracy", "format_compliance", "avg_tokens"]),
                   f"**Result:** `{s['E1']['best']}` is the best template.\n"]
        if "E2" in s:
            md += [f"### E2 - Temperature ({s['E2']['repeats']} repeats of Q01, Q02, Q04)\n",
                   table(s["E2"]["table"], ["temperature", "consistency", "accuracy", "avg_distinct_answers_of_5"]),
                   f"**Result:** temperature `{s['E2']['best']}` gives the most consistent correct answers.\n"]
        if "E3" in s:
            md += ["### E3 - Chunk size / overlap (tokens)\n", table(s["E3"]["table"], ["chunk_size", "overlap", "chunks", "retrieval_hit_rate", "accuracy", "avg_prompt_tokens"]),
                   f"**Result:** `{s['E3']['best']}` tokens.\n"]
        if "E4" in s:
            md += ["### E4 - Top-k\n", table(s["E4"]["table"], ["top_k", "accuracy", "avg_prompt_tokens", "cost_per_1000_questions_usd", "avg_latency_ms"]),
                   f"**Result:** top_k = `{s['E4']['best']}`.\n", "#### Similarity-threshold calibration (top-1 cosine score)\n",
                   table(s["E4"]["thresholds"], ["threshold", "answerable_kept", "unanswerable_rejected"]),
                   f"**Result:** threshold = `{s['E4']['best_threshold']}`.\n"]
        if "E5" in s:
            md += ["### E5 - Grounding (RAG vs model only), judged against the source documents\n",
                   table(s["E5"]["table"], ["mode", "statements", "unsupported_statements", "unsupported_rate"])]
        rec = []
        if "E1" in s: rec.append(f"PROMPT_RAG_VERSION={s['E1']['best'].lstrip('v')}")
        if "E2" in s: rec.append(f"TEMPERATURE={s['E2']['best']}")
        if "E3" in s:
            cs, ov = s["E3"]["best"].split("/")
            rec += [f"CHUNK_SIZE_TOKENS={cs}", f"CHUNK_OVERLAP_TOKENS={ov}"]
        if "E4" in s: rec += [f"TOP_K={s['E4']['best']}", f"SIMILARITY_THRESHOLD={s['E4']['best_threshold']}"]
        md += ["### Recommended configuration (from these results)\n", "```env\n" + "\n".join(rec) + "\n```\n"]
        text = DOC.read_text(encoding="utf-8")
        block = START + "\n" + "\n".join(md) + "\n" + END
        text = re.sub(re.escape(START) + ".*?" + re.escape(END), block, text, flags=re.DOTALL) if START in text else text + "\n" + block + "\n"
        DOC.write_text(text, encoding="utf-8")
        print("\n".join(md))


def export_eval_csv():
    data = json.loads(EVAL.read_text(encoding="utf-8"))
    with open(OUT.parent / "evaluation-set.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "type", "question", "expected_answer_or_outcome", "must_include", "expected_documents"])
        for q in data["questions"]:
            w.writerow([q["id"], q["type"], q["question"], q.get("expected_answer") or q.get("expected_outcome") or q.get("expected_outcome_prefix", ""),
                        "; ".join(q.get("must_include", [])), "; ".join(q.get("expected_documents", []))])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default="E1,E2,E3,E4,E5")
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    export_eval_csv()
    runner = Runner()
    wanted = [e.strip().upper() for e in args.only.split(",")]
    for name in wanted:
        print(f"== running {name}")
        getattr(runner, name.lower())(*( [args.repeats] if name == "E2" else []))
    runner.write_outputs()


if __name__ == "__main__":
    main()
