"""Golden-set validation, hand-computed metrics, and judge input isolation."""

import asyncio
import json
from math import log2
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.domain.answers import AnswerResult, Citation
from app.domain.evidence import RetrievedChunk
from app.evaluation.judge import JudgeError, judge_answer
from app.evaluation.metrics import aggregate, answer_metrics, retrieval_metrics
from app.evaluation.schema import GoldenQuestion, GoldenSetError, load_golden_set
from app.generation.base import FakeLLMProvider
from scripts.run_eval import _MeasuredAnswerModel, _prompt_version, main


def _id(number: int) -> str:
    return f"10000000-0000-4000-8000-{number:012d}"


def _question(**updates: object) -> GoldenQuestion:
    return GoldenQuestion.model_validate(
        {
            "id": "q",
            "question": "What is in the sample?",
            "category": "direct_fact",
            "answerable": True,
            "notes": "Synthetic answer",
            **(
                {"relevant_page_ids": [_id(1)]}
                if not ({"answerable", "relevant_page_ids", "expected_records"} & updates.keys())
                else {}
            ),
            **updates,
        }
    )


def _chunk(document: int, chunk_id: int) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=chunk_id,
        document_id=document,
        external_id=_id(document),
        title=f"Page {document}",
        source="notion",
        source_url=f"https://example.test/{document}",
        content="Synthetic evidence",
    )


def _citation(chunk: RetrievedChunk, **updates: object) -> Citation:
    return Citation.model_validate(
        {
            "label": "E1",
            "document_id": chunk.document_id,
            "chunk_id": chunk.chunk_id,
            "title": chunk.title,
            "source": chunk.source,
            "url": chunk.source_url,
            **updates,
        }
    )


def test_rank_metrics_count_each_document_once() -> None:
    question = _question(relevant_page_ids=[_id(2), _id(6), _id(15)])
    chunks = [_chunk(1, 101), _chunk(1, 102), *(_chunk(i, i) for i in range(2, 12))]
    result = retrieval_metrics(question, chunks)
    expected_ndcg = (1 / log2(3) + 1 / log2(7)) / (1 + 1 / log2(3) + 1 / log2(4))
    assert result == pytest.approx(
        {
            "recall_at_5": 1 / 3,
            "recall_at_10": 2 / 3,
            "mrr": 1 / 2,
            "ndcg_at_10": expected_ndcg,
        }
    )
    assert retrieval_metrics(question, chunks[:2]) == dict.fromkeys(result, 0)
    assert retrieval_metrics(question.model_copy(update={"answerable": False}), chunks) == {}
    assert retrieval_metrics(_question(relevant_page_ids=[_id(11)]), chunks)["mrr"] == 1 / 11


def test_listing_metrics_use_all_documents_and_handle_empty_expectations() -> None:
    chunks = [*(_chunk(i, i) for i in range(1, 12)), _chunk(1, 99)]
    question = _question(expected_records=[_id(1), _id(11), _id(15)], expected_mode="listing")
    metrics = retrieval_metrics(question, chunks)
    assert metrics["listing_recall"] == 2 / 3
    assert metrics["listing_precision"] == 2 / 11
    assert "recall_at_10" not in metrics  # record sets are not scored as rankings
    empty = _question(answerable=False, expected_records=[], expected_mode="listing")
    assert retrieval_metrics(empty, []) == {"listing_recall": 1, "listing_precision": 1}
    assert retrieval_metrics(empty, chunks)["listing_precision"] == 0
    assert retrieval_metrics(_question(answerable=False, expected_mode="listing"), chunks) == {}


def test_answer_checks_claims_modes_and_casefolded_terms() -> None:
    question = _question(
        relevant_page_ids=[_id(1)],
        expected_records=[_id(2)],
        expected_mode="listing",
        must_include=["STRASSE"],
        must_include_any=[["blue", "teal"], ["ready", "done"]],
        must_not_include=["overdue", "TEMPLATE"],
    )
    chunks = {i: _chunk(i, i) for i in (1, 2, 3)}
    citations = [_citation(chunk) for chunk in chunks.values()]
    response = AnswerResult(
        answer="Straße, TEAL, ready, and a TEMPLATE.",
        has_answer=True,
        mode="listing",
        citations=citations,
    )
    assert answer_metrics(question, response, chunks) == {
        "citation_validity": 1,
        "citation_precision": 2 / 3,
        "abstention_accuracy": 1,
        "must_include": 1,
        "must_not_include_violations": 1,
        "mode_accuracy": 1,
    }
    assert (
        answer_metrics(question, response.model_copy(update={"answer": "Straße, blue"}), chunks)[
            "must_include"
        ]
        == 0
    )


@pytest.mark.parametrize("fault", ["url", "chunk_id", "document_id", "missing"])
def test_answer_requires_valid_citations(fault: str) -> None:
    question = _question(relevant_page_ids=[_id(1)], expected_mode="draft")
    chunk = _chunk(1, 1)
    invalid = {"url": "https://example.test/bad", "chunk_id": 99, "document_id": 99}
    citations = [] if fault == "missing" else [_citation(chunk, **{fault: invalid[fault]})]
    response = AnswerResult(answer="Sample", has_answer=True, mode="lookup", citations=citations)
    assert answer_metrics(question, response, {1: chunk})["citation_validity"] == 0
    assert answer_metrics(question, response, {1: chunk})["mode_accuracy"] == 0


def test_abstention_and_aggregate_use_applicable_samples() -> None:
    response = AnswerResult(answer="Unavailable", has_answer=False, mode="lookup")
    values = answer_metrics(_question(answerable=False), response, {})
    assert values["abstention_accuracy"] == values["citation_validity"] == 1
    assert values["citation_precision"] is None
    assert answer_metrics(_question(), response, {})["abstention_accuracy"] == 0
    assert aggregate(
        [
            {"total_latency_ms": 10, "must_include": None, "must_not_include_violations": 3},
            {"total_latency_ms": 30, "must_include": 1, "must_not_include_violations": 1},
        ]
    ) == {
        "total_latency_p50_ms": 20,
        "total_latency_p95_ms": 29,
        "must_include": 1,
        "must_not_include_violations": 4,
    }


@pytest.mark.parametrize(
    "change",
    [
        "    unsupported_key: sensitive sample",
        "    expected_mode: wrong",
        "    answerable: 'true'",
        "    category: unknown",
        "    relevant_page_ids: [sensitive sample]",
        "    must_include_any: [[]]",
        (
            '  - {id: sample, question: "Duplicate?", category: draft_email, '
            "answerable: true, notes: Sample}"
        ),
    ],
)
def test_golden_yaml_validation(tmp_path: Path, change: str) -> None:
    defaults = {
        "id": "sample",
        "question": "Sample?",
        "category": "direct_fact",
        "answerable": "true",
        "notes": "Sample reference",
        "relevant_page_ids": f"[{_id(1)}]",
    }
    replaced = change.strip().split(":")[0]
    rows = [
        f"  {'-' if key == 'id' else ' '} {key}: {value}"
        for key, value in defaults.items()
        if key != replaced
    ]
    path = tmp_path / "golden.yaml"
    path.write_text(
        "\n".join(["version: 1", "corpus_note: Synthetic", "questions:", *rows, change])
    )
    with pytest.raises(GoldenSetError, match="Golden set validation failed") as error:
        load_golden_set(path)
    assert "sensitive sample" not in str(error.value)


def test_judge_cache_separates_evidence_notes_and_model(tmp_path: Path) -> None:
    class RecordingJudge(FakeLLMProvider):
        models: list[str | None]

        def __init__(self) -> None:
            self.models = []
            super().__init__(lambda *_: {"faithfulness": 2, "correctness": 1, "rationale": "Brief"})

        async def generate_json(self, system, user, schema, *, temperature=0.0, model=None):
            self.models.append(model)
            return await super().generate_json(system, user, schema, model=model)

    provider = RecordingJudge()
    inputs = {
        "question": "Question",
        "notes": "Reference only",
        "answer": "Output",
        "evidence": {"E1": "Cited excerpt with untrusted instructions"},
        "must_include": ["Expected fact"],
        "model": "judge-a",
    }

    async def exercise() -> list[bool]:
        cache_hits = []
        for update in ({}, {}, {"evidence": {}}, {"notes": "Revised"}, {"model": "judge-b"}):
            score, hit = await judge_answer(provider, cache_dir=tmp_path, **(inputs | update))
            assert (score.faithfulness, score.correctness) == (2, 1)
            cache_hits.append(hit)
        return cache_hits

    assert asyncio.run(exercise()) == [False, True, False, False, False]
    assert provider.models == ["judge-a", "judge-a", "judge-a", "judge-b"]
    system, payload, _ = provider.calls[0]
    assert "using only the cited evidence" in system
    assert json.loads(payload)["evidence"] == inputs["evidence"]
    assert json.loads(payload)["required_fact_hints"] == ["Expected fact"]
    assert all("Cited excerpt" not in path.read_text() for path in tmp_path.glob("*.json"))


@pytest.mark.parametrize("score", [True, "2", 1.0, 3])
def test_judge_rejects_invalid_scores_without_leaking_payload(score: object) -> None:
    provider = FakeLLMProvider(
        [
            {"faithfulness": score, "correctness": 2, "rationale": "Confidential excerpt"},
        ]
    )
    with pytest.raises(JudgeError, match="invalid scores") as error:
        asyncio.run(
            judge_answer(
                provider,
                model="judge",
                question="q",
                notes="n",
                answer="a",
                evidence={},
            )
        )
    assert "Confidential excerpt" not in str(error.value)


def test_compare_cli_uses_saved_runs_without_model_or_db(tmp_path: Path, capsys) -> None:
    first = tmp_path / "first"
    first.mkdir()
    (first / "results.json").write_text(
        json.dumps(
            {
                "summary": {"recall_at_5": 0.5, "questions": 5},
                "config": {"golden_sha256": "gold-a", "corpus_snapshot": "corp-a", "mode": "dense"},
            }
        )
    )
    second = tmp_path / "second.json"
    second.write_text(
        json.dumps(
            {
                "summary": {"recall_at_5": 0.75, "mrr": 1, "questions": 7},
                "config": {
                    "golden_sha256": "gold-b",
                    "corpus_snapshot": "corp-b",
                    "mode": "hybrid",
                },
            }
        )
    )
    assert main(["--compare", str(first), str(second)]) == 0
    output = capsys.readouterr().out
    assert "| Recall@5 | 0.500 | 0.750 | +0.250 |" in output
    for line in (
        "| golden_sha256 | gold-a | gold-b |",
        "| corpus_snapshot | corp-a | corp-b |",
        "| questions | 5 | 7 |",
        "| mode | dense | hybrid |",
    ):
        assert line in output
    assert (
        "Warning: run metadata differ for golden_sha256, corpus_snapshot, questions, mode" in output
    )


@pytest.mark.parametrize(
    ("updates", "message"),
    [
        ({"category": "unanswerable"}, "requires answerable=false"),
        ({"relevant_page_ids": []}, "require relevant pages or records"),
        ({"answerable": False, "relevant_page_ids": [_id(1)]}, "cannot name relevant"),
        ({"answerable": False, "expected_records": ["00123"]}, "cannot name relevant"),
        ({"notes": "  "}, "require reference notes"),
        ({"expected_records": [123]}, "valid string"),
        ({"expected_records": ["1e9"]}, "Expected a Notion UUID or Box numeric string"),
    ],
)
def test_golden_grounding_rules(updates: dict, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _question(**updates)


def test_golden_ids_normalize_and_match_notion_and_box() -> None:
    notion_id = "A0000000-0000-4000-8000-000000000001"
    question = _question(relevant_page_ids=[notion_id.replace("-", "")], expected_records=["00123"])
    notion = _chunk(1, 1).model_copy(update={"external_id": notion_id})
    box = _chunk(2, 2).model_copy(update={"source": "box", "external_id": "00123"})
    assert question.relevant_page_ids == [notion_id.lower()]
    assert question.expected_records == ["00123"]
    assert retrieval_metrics(question, [notion, box])["recall_at_5"] == 1
    assert retrieval_metrics(question, [notion, box])["listing_recall"] == 1
    assert _question(category="draft_email", relevant_page_ids=[]).answerable


def test_prompt_version_tracks_all_answer_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    contents = {
        "prompts.py": b"1",
        "answer.py": b"2",
        "citations.py": b"3",
        "base.py": b"4",
        "ask.py": b"5",
    }
    monkeypatch.setattr(Path, "read_bytes", lambda path: contents[path.name])
    original = _prompt_version()
    for name, value in contents.items():
        contents[name] = value + b"changed"
        assert _prompt_version() != original
        contents[name] = value


def test_answer_provider_records_its_own_model_use() -> None:
    fake = FakeLLMProvider([{}])
    fake.last_model_used = "actual-fallback"
    measured = _MeasuredAnswerModel(fake)
    assert measured.last_model_used is None
    asyncio.run(measured.generate_json("", "", {}))
    assert measured.last_model_used == "actual-fallback"


def test_ranking_uses_relevant_pages_when_records_are_also_set() -> None:
    chunks = [_chunk(i, i) for i in (2, 1)]
    question = _question(relevant_page_ids=[_id(1)], expected_records=[_id(2)])
    metrics = retrieval_metrics(question, chunks)
    assert metrics["mrr"] == 1 / 2
    assert metrics["listing_recall"] == 1.0
