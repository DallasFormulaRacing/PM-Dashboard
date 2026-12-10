"""Markdown reports and comparisons for saved evaluation runs."""

import json
import re
from html import escape
from pathlib import Path
from typing import Any

_COLUMNS = {
    "recall_at_5": "Recall@5",
    "recall_at_10": "Recall@10",
    "mrr": "MRR",
    "ndcg_at_10": "nDCG@10",
    "listing_recall": "Listing recall",
    "listing_precision": "Listing precision",
    "citation_validity": "Citation validity",
    "citation_precision": "Citation precision",
    "abstention_accuracy": "Abstention accuracy",
    "must_include": "Required terms",
    "must_not_include_violations": "Forbidden terms",
    "mode_accuracy": "Mode accuracy",
    "faithfulness": "Faithfulness",
    "correctness": "Correctness",
    "routing_latency_p50_ms": "Routing p50 ms",
    "routing_latency_p95_ms": "Routing p95 ms",
    "retrieval_latency_p50_ms": "Retrieval p50 ms",
    "retrieval_latency_p95_ms": "Retrieval p95 ms",
    "answer_latency_p50_ms": "Answer p50 ms",
    "answer_latency_p95_ms": "Answer p95 ms",
    "total_latency_p50_ms": "Total p50 ms",
    "total_latency_p95_ms": "Total p95 ms",
}


def _format(value: float | None) -> str:
    if value is None:
        return "—"
    return str(value) if isinstance(value, int) else f"{value:.3f}"


def _cell(value: str) -> str:
    escaped = escape(value, quote=False).replace("\n", " ")
    return re.sub(r"([\\|`*\[\]_])", r"\\\1", escaped)


def render_report(
    config: dict[str, Any],
    summary: dict[str, Any],
    categories: dict[str, dict[str, Any]],
    failures: dict[str, list[str]],
) -> str:
    columns = [key for key in _COLUMNS if key in summary]
    lines = ["# RAG evaluation", "", "## Configuration", ""]
    lines.extend(
        f"- **{key}** {_cell(json.dumps(value, ensure_ascii=False))}"
        for key, value in config.items()
    )
    lines.extend(
        [
            "",
            "## Overall",
            "",
            f"Questions: {summary['questions']} · Errored: {summary['errored']}",
            (
                f"Routes: {summary['route_origins']['llm']} LLM, "
                f"{summary['route_origins']['fallback']} fallback"
            ),
            "",
            "| Metric | Value | n |",
            "| --- | --- | --- |",
        ]
    )
    lines.extend(
        f"| {_COLUMNS[key]} | {_format(summary[key])} | {summary['n'][key]} |" for key in columns
    )
    lines.extend(["", "## By category", ""])
    headers = ["Category", "Questions", "Errored", *(_COLUMNS[key] for key in columns)]
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("| " + " | ".join(["---"] * len(headers)) + " |")
    for category, scores in sorted(categories.items()):
        cells = [category, str(scores["questions"]), str(scores["errored"])]
        cells.extend(
            f"{_format(scores.get(key))} (n={scores['n'][key]})" if key in scores["n"] else "—"
            for key in columns
        )
        lines.append("| " + " | ".join(cells) + " |")
    lines.extend(["", "## Failures", ""])
    for qid, reasons in failures.items():
        lines.append(f"- **{_cell(qid)}** — {', '.join(reasons)}")
    if not failures:
        lines.append("None.")
    return "\n".join(lines) + "\n"


def _read_run(path: Path) -> dict[str, Any]:
    if path.is_dir():
        path = path / "results.json"
    run = json.loads(path.read_text(encoding="utf-8"))
    summary = run["summary"]
    if not isinstance(summary, dict) or any(
        type(summary.get(key)) not in (int, float, type(None)) for key in _COLUMNS
    ):
        raise ValueError("Invalid run summary")
    return run


def _provenance(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "golden_sha256": run.get("config", {}).get("golden_sha256"),
        "corpus_snapshot": run.get("config", {}).get("corpus_snapshot"),
        "questions": run["summary"].get(
            "questions", len(run["questions"]) if "questions" in run else None
        ),
        "mode": run.get("config", {}).get("mode"),
    }


def compare_runs(baseline: Path, candidate: Path) -> str:
    first, second = _read_run(baseline), _read_run(candidate)
    left_config, right_config = _provenance(first), _provenance(second)
    lines = ["| Run metadata | First run | Second run |", "| --- | --- | --- |"]
    differences = []
    for key, left in left_config.items():
        right = right_config[key]
        lines.append(
            f"| {key} | {_cell(str(left if left is not None else '—'))} | "
            f"{_cell(str(right if right is not None else '—'))} |"
        )
        if left != right:
            differences.append(key)
    if differences:
        lines.extend(["", f"Warning: run metadata differ for {', '.join(differences)}."])
    before, after = first["summary"], second["summary"]
    lines.extend(["", "| Metric | First run | Second run | Delta |", "| --- | --- | --- | --- |"])
    for key, label in _COLUMNS.items():
        left, right = before.get(key), after.get(key)
        if left is None and right is None:
            continue
        delta = f"{right - left:+.3f}" if left is not None and right is not None else "—"
        lines.append(f"| {label} | {_format(left)} | {_format(right)} | {delta} |")
    return "\n".join(lines)
