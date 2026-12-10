"""Resolve model citations against the evidence actually packed for generation."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from html import unescape

from app.domain.answers import Citation
from app.domain.evidence import Evidence

_BRACKETED = re.compile(r"\[[^\[\]\n]*\]|【[^【】\n]*】")
_LABEL = re.compile(r"E([0-9]+)(?:\s*[-–]\s*E([0-9]+))?", re.IGNORECASE)
_MARKDOWN_LINK = re.compile(r"!?\[((?:[^\[\]\n]|\[[^\[\]\n]*\])*)\]\(")
_DESTINATION_PART = re.compile(r"""\\.|"[^"\n]*"|'[^'\n]*'|[()\n]""")
_HTML_TAG = re.compile(
    r"""<!--[\s\S]*?-->|</?[A-Za-z][\w:-]*(?=[\s/>])(?:[^<>"']|"[^"]*"|'[^']*')*>""",
)

_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_DOMAIN_PREFIX = rf"(?:{_HOST_LABEL}\.)+"
# Keep dotted prose and names (e.g., Node.js) unless they have a URL path.
_TLDS = r"ai|app|au|biz|ca|cloud|co|com|dev|edu|example|gov|info|io|me|mil|net|org|uk|us"
_URL_CHAR = r"""[^\s<>"'\x60\[\]()【】]"""
_URL_TAIL = rf"(?:{_URL_CHAR}|\({_URL_CHAR}*\))*"
_LINK_TOKEN = re.compile(
    rf"(?<![\w.@/])(?:"
    rf"((?:https?|javascript|data|mailto|ftp|file|vbscript)[:：﹕])"
    rf"(?://\[[0-9a-f:.%]+\])?{_URL_TAIL}"
    rf"|//(?:\[[0-9a-f:.%]+\]|{_HOST_LABEL}){_URL_TAIL}"
    rf"|{_DOMAIN_PREFIX}[a-z]{{2,}}(?=/){_URL_TAIL}"
    rf"|(?=www\.){_DOMAIN_PREFIX}[a-z]{{2,}}(?![\w-]|\.\w){_URL_TAIL}"
    rf"|{_DOMAIN_PREFIX}(?:{_TLDS})(?![\w-]|\.\w){_URL_TAIL}"
    rf")",
    re.IGNORECASE,
)
_TRAILING_PUNCTUATION = ".,!?;:。！？；："
_MAX_CITATION_RANGE = 1000


@dataclass(frozen=True, slots=True)
class ResolvedCitations:
    answer: str
    citations: list[Citation]
    dropped_labels: list[str]


def _citation_labels(value: str) -> list[str] | None:
    value = value.strip()
    if _BRACKETED.fullmatch(value):
        value = value[1:-1].strip()
    labels: list[str] = []
    recognized = False
    for part in re.split(r"\s*[,;]\s*", value):
        match = _LABEL.fullmatch(part)
        if match is None:
            if part:
                labels.append(part)
            continue
        recognized = True
        first = match[1].lstrip("0") or "0"
        if match[2] is None:
            labels.append(f"E{first}")
            continue
        last = match[2].lstrip("0") or "0"
        if max(len(first), len(last)) <= 9 and 0 <= int(last) - int(first) < _MAX_CITATION_RANGE:
            labels.extend(f"E{index}" for index in range(int(first), int(last) + 1))
        else:
            labels.append(f"E{first}-E{last}")
    return labels if recognized else None


def _destination_end(text: str, start: int) -> int | None:
    depth = 1
    for part in _DESTINATION_PART.finditer(text, start):
        token = part[0]
        if token == "\n":
            break
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
            if depth == 0:
                return part.end()
    return None


def _strip_markdown_destinations(text: str) -> str:
    pieces: list[str] = []
    cursor = 0
    for match in _MARKDOWN_LINK.finditer(text):
        if match.start() < cursor:
            continue
        end = _destination_end(text, match.end())
        if end is not None:
            label = match[1]
            plain_label = f"[{label}]" if _citation_labels(label) else label
            pieces.extend((text[cursor:match.start()], plain_label))
            cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _keep_trailing_punctuation(match: re.Match[str]) -> str:
    target = match[0][len(match[1] or ""):]
    return target[len(target.rstrip(_TRAILING_PUNCTUATION)):]


def strip_urls(text: str) -> str:
    text = _strip_markdown_destinations(unescape(text))
    text = _HTML_TAG.sub("", text)
    return _LINK_TOKEN.sub(_keep_trailing_punctuation, text).strip()


def resolve_citations(
    answer: str, labels: Sequence[str], evidence: Sequence[Evidence],
) -> ResolvedCitations:
    by_label = {item.label: item.chunk for item in evidence}
    valid: dict[str, Citation] = {}
    dropped: dict[str, None] = {}

    def add_label(label: str) -> bool:
        chunk = by_label.get(label)
        if chunk is None:
            dropped[label] = None
            return False
        if label not in valid:
            valid[label] = Citation(
                label=label,
                document_id=chunk.document_id,
                chunk_id=chunk.chunk_id,
                title=chunk.title,
                source=chunk.source,
                url=chunk.source_url,
                heading_path=chunk.heading_path,
            )
        return True

    def clean_marker(match: re.Match[str]) -> str:
        group = _citation_labels(match[0])
        if group is None:
            return match[0]
        return "".join(f"[{label}]" for label in dict.fromkeys(group) if add_label(label))

    cleaned = _BRACKETED.sub(clean_marker, strip_urls(answer)).strip()
    for value in labels:
        for label in _citation_labels(value) or [value]:
            add_label(label)
    return ResolvedCitations(cleaned, list(valid.values()), list(dropped))
