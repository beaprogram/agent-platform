"""The evaluation's data and scoring, without any model or network call."""

from eval import run_eval as ev


def test_question_set_shape():
    questions = ev.load_questions()
    assert len([q for q in questions if q["answer_facts"]]) == 30
    assert len([q for q in questions if not q["answer_facts"]]) == 5


def test_every_answerable_question_has_a_chunk_holding_its_facts():
    chunks = ev.load_chunker()((ev.HERE / "corpus" / "handbook.md").read_text(encoding="utf-8"))
    for q in ev.load_questions():
        if q["answer_facts"]:
            assert ev.relevant_chunks(chunks, q["answer_facts"]), q["id"]


def test_retrieval_metrics():
    assert ev.retrieval_metrics([4, 2, 7], {2}) == {"recall@1": 0.0, "recall@3": 1.0, "recall@5": 1.0, "rr": 0.5}


def test_retrieval_ranks_by_the_given_embedding():
    def embed(texts, _kind):
        return [[1.0, 0.0] if "leave" in t else [0.0, 1.0] for t in texts]

    report = ev.evaluate_retrieval(embed, ["sick leave policy", "laptops"],
                                   [{"id": "1", "question": "leave?", "answer_facts": ["sick"]}])
    assert report["mrr"] == 1.0


def test_answer_scoring_and_declines():
    answerable = {"answer_facts": ["18"]}
    assert ev.score_answer(answerable, "You get 18 days.", [{"text": "receive 18 vacation days"}]) == {
        "answerable": True, "correct": True, "citation_supports_answer": True}
    assert ev.score_answer({"answer_facts": []}, "I do not have that information.", [])["declined"] is True
    assert ev.score_answer({"answer_facts": []}, "Dental is capped at $2,000.", [])["declined"] is False


def test_summary_counts_unsupported_answers():
    summary = ev.summarise_answers([
        {"answerable": True, "correct": True, "citation_supports_answer": False, "latency_ms": 100},
        {"answerable": False, "declined": False, "latency_ms": 300},
    ])
    assert summary["correct"] == 1.0 and summary["unsupported_answers"] == 1 and summary["latency_ms_median"] == 200
