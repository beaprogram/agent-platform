"""Retrieval and answer evaluation for the agent, on a fictional handbook.

Retrieval (no AWS needed):

    python -m eval.run_eval retrieval --embedder local     # sentence-transformers all-MiniLM-L6-v2, free
    python -m eval.run_eval retrieval --embedder jina      # the deployed model; needs JINA_API_KEY

The handbook is chunked with the production chunker (ingestion/handler.py). A chunk is relevant to a
question when it contains every fact in the question's label. Reports Recall@1/3/5 (the agent uses
the top 3) and MRR.

End to end, against a deployed stack (calls the model provider through the API):

    python -m eval.run_eval answers --api-url https://.../chat --id-token "$TOKEN"

Reports answers containing every labelled fact, citations that contain the facts, how often the agent
answers the five questions the handbook does not cover (it should decline), and latency.

The local-model run measures the chunking and the question set, not the deployed embedding model.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import statistics
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REFUSALS = ("do not have", "don't have", "no information", "not covered", "couldn't find", "could not find", "not in the")


def load_chunker():
    os.environ.setdefault("CHUNKS_TABLE", "eval-unused")
    os.environ.setdefault("EMBEDDINGS_SECRET_ARN", "eval-unused")
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
    spec = importlib.util.spec_from_file_location("ingestion_handler", ROOT / "ingestion" / "handler.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._chunk


def load_questions() -> list[dict]:
    lines = (HERE / "questions.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def relevant_chunks(chunks: list[str], facts: list[str]) -> set[int]:
    return {i for i, c in enumerate(chunks) if facts and all(f.lower() in c.lower() for f in facts)}


def retrieval_metrics(ranked: list[int], relevant: set[int]) -> dict[str, float]:
    out = {f"recall@{k}": float(bool(set(ranked[:k]) & relevant)) for k in (1, 3, 5)}
    out["rr"] = next((1.0 / (i + 1) for i, c in enumerate(ranked) if c in relevant), 0.0)
    return out


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def evaluate_retrieval(embed, chunks: list[str], questions: list[dict]) -> dict:
    vectors = embed(chunks, "passage")
    rows = []
    for q in questions:
        if not q["answer_facts"]:
            continue
        relevant = relevant_chunks(chunks, q["answer_facts"])
        [qv] = embed([q["question"]], "query")
        ranked = sorted(range(len(chunks)), key=lambda i: -cosine(qv, vectors[i]))
        rows.append({"id": q["id"], "question": q["question"], "relevant": sorted(relevant), "top3": ranked[:3],
                     **retrieval_metrics(ranked, relevant)})
    mean = lambda k: round(sum(r[k] for r in rows) / len(rows), 3)  # noqa: E731
    return {"chunks": len(chunks), "questions": len(rows),
            "recall@1": mean("recall@1"), "recall@3": mean("recall@3"), "recall@5": mean("recall@5"),
            "mrr": mean("rr"), "rows": rows}


def score_answer(question: dict, reply: str, citations: list[dict]) -> dict:
    text = reply.lower()
    if not question["answer_facts"]:
        declined = any(r in text for r in REFUSALS)
        return {"answerable": False, "declined": declined}
    correct = all(f.lower() in text for f in question["answer_facts"])
    cited = any(all(f.lower() in (c.get("text") or "").lower() for f in question["answer_facts"]) for c in citations)
    return {"answerable": True, "correct": correct, "citation_supports_answer": cited}


def summarise_answers(rows: list[dict]) -> dict:
    answerable = [r for r in rows if r.get("answerable")]
    unanswerable = [r for r in rows if r.get("answerable") is False]
    latencies = [r["latency_ms"] for r in rows if "latency_ms" in r]
    return {
        "answerable": len(answerable),
        "correct": round(sum(r["correct"] for r in answerable) / len(answerable), 3) if answerable else None,
        "citation_supports_answer": round(sum(r["citation_supports_answer"] for r in answerable) / len(answerable), 3) if answerable else None,
        "unanswerable": len(unanswerable),
        "unsupported_answers": sum(not r["declined"] for r in unanswerable),
        "errors": sum("error" in r for r in rows),
        "latency_ms_median": round(statistics.median(latencies)) if latencies else None,
    }


def _local_embedder():
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer("all-MiniLM-L6-v2")
    return lambda texts, _kind: [v.tolist() for v in model.encode(texts, normalize_embeddings=True)]


def _jina_embedder():
    key = os.environ["JINA_API_KEY"]

    def embed(texts, kind):
        body = json.dumps({"model": "jina-embeddings-v3", "normalized": True, "input": texts,
                           "task": "retrieval.query" if kind == "query" else "retrieval.passage"}).encode()
        req = urllib.request.Request("https://api.jina.ai/v1/embeddings", data=body,
                                     headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            return [d["embedding"] for d in json.loads(resp.read())["data"]]

    return embed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="mode", required=True)
    r = sub.add_parser("retrieval")
    r.add_argument("--embedder", choices=["local", "jina"], default="local")
    a = sub.add_parser("answers")
    a.add_argument("--api-url", required=True)
    a.add_argument("--id-token", required=True)
    args = parser.parse_args(argv)

    questions = load_questions()
    if args.mode == "retrieval":
        chunks = load_chunker()((HERE / "corpus" / "handbook.md").read_text(encoding="utf-8"))
        embed = _local_embedder() if args.embedder == "local" else _jina_embedder()
        report = {"embedder": args.embedder, **evaluate_retrieval(embed, chunks, questions)}
        print(json.dumps({k: v for k, v in report.items() if k != "rows"}))
        for row in report["rows"]:
            if not row["recall@3"]:
                print(f"  not in top 3: {row['id']} {row['question']!r}")
    else:
        rows = []
        for q in questions:
            started = time.perf_counter()
            req = urllib.request.Request(args.api_url, data=json.dumps({"message": q["question"]}).encode(),
                                         headers={"Authorization": args.id_token, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=90) as resp:
                    data = json.loads(resp.read())
                rows.append({"id": q["id"], "latency_ms": (time.perf_counter() - started) * 1000,
                             **score_answer(q, data.get("reply", ""), data.get("citations", []))})
            except Exception as e:  # noqa: BLE001 - report every failure, keep going
                rows.append({"id": q["id"], "error": str(e), "answerable": bool(q["answer_facts"]),
                             "correct": False, "citation_supports_answer": False, "declined": False})
        report = {"mode": "answers", **summarise_answers(rows), "rows": rows}
        print(json.dumps({k: v for k, v in report.items() if k != "rows"}))
    out = HERE / "results" / f"{args.mode}-{getattr(args, 'embedder', 'api')}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
