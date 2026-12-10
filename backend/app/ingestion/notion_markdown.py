"""Conservative cleanup and heading sections for Notion enhanced Markdown v1.

Parse source spans without rendering HTML or following links. CommonMark handles
code, lists and pipe tables; Notion containers remain indivisible blocks.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from html import unescape
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline, html_inline, image

from app.domain.documents import DocumentSection

PARSER = MarkdownIt("commonmark").enable("table")
PROTECTED = re.compile(
    r"^\s*<(callout|details|table|ul|ol|synced_block|synced_block_reference)\b[^>]*>"
)
LAYOUT = re.compile(r"^<(\/?)(columns|column)\b[^>]*>\s*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
EMPTY_ITEM = re.compile(r"\s*(?:[-+*]|\d+[.)])\s*(?:\[[ xX]\])?\s*")
EMPTY_BLOCK = re.compile(r"<(?:p|empty-block)\s*/>")
EMPTY_MEDIA = re.compile(r"<(?:pdf|img|image|audio|video|file|embed)\s*/>", re.IGNORECASE)
EMPTY_PDF = re.compile(r"""<pdf\s+src\s*=\s*(?:""|'')\s*>\s*</pdf\s*>""", re.IGNORECASE)
MEDIA_TAG = re.compile(r"<(/?)(pdf|img|image|audio|video|file|embed)(?=[\s/>])", re.IGNORECASE)
UNKNOWN = re.compile(r"<unknown\b", re.IGNORECASE)
# User mentions carry the person's email in the url attribute; keep only the display name.
MENTION_USER = re.compile(
    r"<mention-user\b[^>]*?(?:/>|>(.*?)</mention-user\s*>)", re.IGNORECASE | re.DOTALL,
)
MENTION_LEFTOVER = re.compile(r"</?mention-user\b[^>]*>?", re.IGNORECASE)
EMBED_NAMES = frozenset({
    "drive", "figma", "external_object_instance", "embed", "bookmark", "link_preview",
    "google_drive", "github",
    "miro", "loom", "youtube", "video", "audio", "file", "pdf", "image",
})
LIST_TOKENS = {"bullet_list_open", "ordered_list_open"}
MEDIA = re.compile(
    r"<(?:pdf|image|audio|video|file|embed)\b[^>]*(?:src|source)=|!\[[^\]]*\]\(|<img\b",
    re.IGNORECASE,
)
ATTACHMENT_ERROR = "Attachment/media content requires a separate approved extraction step"
HTML_ATTRIBUTE = re.compile(r"""([^\s=]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")
PLACEHOLDERS = frozenset(
    {
        "Provide an overview of the task and related details.",
        "Provide an overview of the project and related details.",
    }
)


class MarkdownExtractionError(ValueError):
    """Content cannot be normalized with trustworthy structural boundaries."""


@dataclass(frozen=True)
class MarkdownBlock:
    text: str
    kind: str
    start: int  # zero-based inclusive source line
    end: int  # exclusive source line
    heading_level: int = 0
    heading: str = ""


@dataclass(frozen=True)
class MarkdownCleanupResult:
    sections: tuple[DocumentSection, ...]
    removed_placeholders: int
    removed_empty_items: int
    removed_empty_blocks: int
    unextracted_attachment_names: tuple[str, ...] = ()
    unextracted_embed_names: tuple[str, ...] = ()

    def metadata(self) -> dict[str, str | int | list[str]]:
        return {
            "version": "notion-cleanup-v1",
            "removed_placeholders": self.removed_placeholders,
            "removed_empty_items": self.removed_empty_items,
            "removed_empty_blocks": self.removed_empty_blocks,
            "unextracted_attachment_count": len(self.unextracted_attachment_names),
            "unextracted_attachment_names": list(self.unextracted_attachment_names),
            "unextracted_embed_count": len(self.unextracted_embed_names),
            "unextracted_embed_names": list(self.unextracted_embed_names),
        }

    def extraction_warnings(self) -> list[dict[str, str]]:
        return [
            {"kind": kind, "name": name}
            for kind, names in (
                ("attachment_not_extracted", self.unextracted_attachment_names),
                ("embed_not_extracted", self.unextracted_embed_names),
            )
            for name in names
        ]


def _track_span(rule: Callable[[StateInline, bool], bool]) -> Callable[[StateInline, bool], bool]:
    def parse(state: StateInline, silent: bool) -> bool:
        start = state.pos
        matched = rule(state, silent)
        if matched and not silent:
            state.tokens[-1].meta["source_span"] = (start, state.pos)
        return matched

    return parse


MEDIA_PARSER = MarkdownIt("commonmark")
MEDIA_PARSER.inline.ruler.at("image", _track_span(image))
MEDIA_PARSER.inline.ruler.at("html_inline", _track_span(html_inline))


def _attachment_name(value: str) -> str:
    # Strip URL parameters both before and after decoding, then keep only a basename.
    try:
        url = urlsplit(unescape(value).strip())
    except ValueError:
        return ""
    if url.scheme == "data":
        return "unnamed"
    path = re.split(r"[?#]", unquote(url.path), maxsplit=1)[0].replace("\\", "/")
    name = path.rsplit("/", 1)[-1]
    name = re.sub(r"[\[\]<>|`\x00-\x1f\x7f]", " ", name)
    return " ".join(name.split())


def _tag_attributes(attributes: str) -> dict[str, str]:
    return {
        name.casefold(): double or single or bare
        for name, double, single, bare in HTML_ATTRIBUTE.findall(attributes)
    }


def _tag_attachment_name(tag: str, name_end: int) -> str:
    attributes = _tag_attributes(tag[name_end:])
    for field in ("filename", "name", "file-name", "src", "source", "url", "href"):
        name = _attachment_name(attributes.get(field, ""))
        if name:
            return name
    return "unnamed"


def _replace_attachments(
    text: str,
    *,
    allow: bool,
    separate_lines: bool,
    attachment_names: list[str],
    embed_names: list[str],
) -> tuple[str, int, bool]:
    # Inline parsing ignores escapes and code spans while keeping exact replacement offsets.
    tokens = MEDIA_PARSER.parseInline(text)[0].children or []
    spans: dict[int, tuple[int, str | None]] = {}
    embeds: dict[int, tuple[int, str]] = {}
    unclosed: dict[str, list[int]] = {}
    removed_pdfs = 0
    for token in tokens:
        if token.type == "image":
            start, end = token.meta["source_span"]
            spans[start] = (end, _attachment_name(token.attrGet("src") or "") or "unnamed")
            continue
        if token.type != "html_inline":
            continue
        start, end = token.meta["source_span"]
        unknown = UNKNOWN.match(token.content)
        if unknown:
            if allow and token.content.endswith("/>"):
                alt = _tag_attributes(token.content[unknown.end():-2]).get("alt", "").casefold()
                if alt in EMBED_NAMES and re.match(r"\s", token.content[unknown.end():]):
                    embeds[start] = (end, alt)
                    continue
            raise MarkdownExtractionError("Unresolved Notion block remains in Markdown")
        match = MEDIA_TAG.match(token.content)
        if not match:
            continue
        closing, tag = match[1], match[2].casefold()
        if closing:
            if unclosed.get(tag):
                opening = unclosed[tag].pop()
                name = spans[opening][1]
                if EMPTY_PDF.fullmatch(text[opening:end]):
                    removed_pdfs += 1
                    name = None
                spans[opening] = (end, name)
        elif EMPTY_MEDIA.fullmatch(token.content):
            spans[start] = (end, None)
        else:
            spans[start] = (end, _tag_attachment_name(token.content, match.end()))
            if tag != "img" and not token.content.endswith("/>"):
                unclosed.setdefault(tag, []).append(start)

    parts: list[str] = []
    cursor = 0
    # Only source text counts as evidence when the generated markers are all that remain.
    has_evidence = False
    # Check raw text too, including input that the inline parser did not tokenize as HTML.
    unknown_starts = {match.start() for match in UNKNOWN.finditer(text)}
    if unknown_starts.difference(embeds):
        raise MarkdownExtractionError("Unresolved Notion block remains in Markdown")
    for start, (end, name) in sorted((spans | embeds).items()):
        if start < cursor:
            continue
        original = text[cursor:start]
        parts.append(original)
        has_evidence = has_evidence or bool(original.strip())
        if name is not None:
            if start in embeds:
                embed_names.append(name)
                parts.append(f"[Embedded {name} not extracted]")
            elif not allow:
                raise MarkdownExtractionError(ATTACHMENT_ERROR)
            else:
                attachment_names.append(name)
                marker = f"[Attachment not extracted: {name}]"
                parts.append(f"\n{marker}\n" if separate_lines else marker)
        cursor = end
    tail = text[cursor:]
    parts.append(tail)
    has_evidence = has_evidence or bool(tail.strip())
    remaining = "".join(parts)
    if UNKNOWN.search(remaining):
        raise MarkdownExtractionError("Unresolved Notion block remains in Markdown")
    if MEDIA.search(remaining):
        raise MarkdownExtractionError(ATTACHMENT_ERROR)
    return remaining, removed_pdfs, has_evidence


def _flatten_layout(lines: list[str]) -> list[str]:
    """Remove presentation wrappers while retaining original line positions."""

    output: list[str] = []
    layout_depth = 0
    fence: str | None = None
    for original in lines:
        line = original
        for _ in range(layout_depth):
            if line.startswith("\t"):
                line = line[1:]
            elif line.startswith("    "):
                line = line[4:]
            else:
                break
        marker = FENCE.match(line)
        if fence is not None:
            output.append(line)
            if re.fullmatch(rf" {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}\s*", line):
                fence = None
            continue
        if marker:
            fence = marker[1]
            output.append(line)
            continue
        wrapper = LAYOUT.fullmatch(line)
        if wrapper:
            layout_depth += -1 if wrapper[1] else 1
            if layout_depth < 0:
                raise MarkdownExtractionError("Unbalanced Notion layout wrapper")
            output.append("")
        elif re.fullmatch(r"</?p(?:\s+[^>]*)?>\s*", line):
            output.append("")
        else:
            output.append(line)
    if layout_depth:
        raise MarkdownExtractionError("Unclosed Notion layout wrapper")
    return output


def markdown_blocks(text: str) -> list[MarkdownBlock]:
    """Get source-preserving root blocks; never split inside a container."""

    lines = text.splitlines()
    initial_tokens = PARSER.parse(text)
    code_lines = {
        index
        for token in initial_tokens
        if token.type in {"fence", "code_block"} and token.map
        for index in range(*token.map)
    }
    list_ranges = [
        token.map
        for token in initial_tokens
        if token.type in LIST_TOKENS and token.level == 0 and token.map
    ]
    protected: list[tuple[int, int]] = []
    index = 0
    while index < len(lines):
        match = PROTECTED.match(lines[index]) if index not in code_lines else None
        if not match or lines[index].rstrip().endswith("/>"):
            index += 1
            continue
        tag = match[1]
        start = index
        depth = 0
        inner_fence: str | None = None
        while index < len(lines):
            stripped = lines[index].lstrip(" \t")
            marker = FENCE.match(stripped)
            if inner_fence is not None:
                if re.fullmatch(
                    rf"{re.escape(inner_fence[0])}{{{len(inner_fence)},}}\s*", stripped
                ):
                    inner_fence = None
            elif marker:
                inner_fence = marker[1]
            else:
                for part in re.finditer(rf"<(\/?)({tag})\b[^>]*>", lines[index]):
                    if not part[0].endswith("/>"):
                        depth += -1 if part[1] else 1
            index += 1
            if depth == 0:
                break
        if depth:
            raise MarkdownExtractionError(f"Unclosed Notion {tag} container")
        # CommonMark can lazily continue only the start of a container into a list.
        if not any(first <= start and index <= last for first, last in list_ranges):
            protected.append((start, index))

    blocks: list[MarkdownBlock] = []

    def parse_segment(start: int, end: int) -> None:
        segment = "\n".join(lines[start:end])
        tokens = PARSER.parse(segment)
        cursor = start
        for pos, token in enumerate(tokens):
            if token.level != 0 or token.map is None or token.nesting < 0:
                continue
            first, last = (value + start for value in token.map)
            if first < cursor:
                continue
            # Markdown reference definitions have no rendered token; retain them.
            gap = "\n".join(lines[cursor:first]).strip()
            if gap:
                blocks.append(MarkdownBlock(gap, "structured", cursor, first))
            raw = "\n".join(lines[first:last]).strip("\n")
            kind = {
                "heading_open": "heading",
                "paragraph_open": "prose",
                "bullet_list_open": "list",
                "ordered_list_open": "list",
                "table_open": "table",
                "fence": "code",
                "code_block": "code",
                "hr": "divider",
            }.get(token.type, "structured")
            title = tokens[pos + 1].content if kind == "heading" else ""
            # Color/toggle attributes are presentation, not heading text.
            title = re.sub(r'\s+\{(?:color|toggle)="[^}]*\}\s*$', "", title)
            blocks.append(
                MarkdownBlock(
                    raw,
                    kind,
                    first,
                    last,
                    int(token.tag[1:]) if kind == "heading" else 0,
                    title,
                )
            )
            cursor = last
        remainder = "\n".join(lines[cursor:end]).strip()
        if remainder:
            blocks.append(MarkdownBlock(remainder, "structured", cursor, end))

    cursor = 0
    for start, end in protected:
        parse_segment(cursor, start)
        kind = "table" if lines[start].lstrip().startswith("<table") else "structured"
        blocks.append(MarkdownBlock("\n".join(lines[start:end]), kind, start, end))
        cursor = end
    parse_segment(cursor, len(lines))
    return blocks


def markdown_list_items(text: str) -> list[tuple[str, bool]]:
    """Return source text and whether each top-level item contains block structure."""

    lines = text.splitlines()
    items: list[tuple[str, bool]] = []
    start = end = 0
    structured = False
    for token in PARSER.parse(text):
        if token.type == "list_item_open" and token.level == 1 and token.map:
            start, end = token.map
            structured = False
        elif token.type == "list_item_close" and token.level == 1:
            items.append(("\n".join(lines[start:end]), structured))
        elif (
            token.level == 2 and token.type not in {"paragraph_open", "paragraph_close"}
        ) or (
            token.type == "inline"
            and any(PROTECTED.match(line) for line in token.content.splitlines())
        ):
            structured = True
    return items


def _remove_empty_items(text: str) -> tuple[str, int]:
    lines = text.splitlines()
    count = 0
    while True:
        empty_lines: set[int] = set()
        for token in PARSER.parse("\n".join(lines)):
            if token.type == "list_item_open" and token.map:
                start, end = token.map
                if EMPTY_ITEM.fullmatch("\n".join(lines[start:end])):
                    empty_lines.update(range(start, end))
                    count += 1
        if not empty_lines:
            return "\n".join(lines), count
        lines = [line for index, line in enumerate(lines) if index not in empty_lines]


def _strip_user_mentions(text: str) -> str:
    text = MENTION_USER.sub(lambda match: (match.group(1) or "").strip(), text)
    # Unclosed or malformed tags would otherwise keep the email in their url attribute.
    return MENTION_LEFTOVER.sub("", text)


def clean_notion_markdown(
    markdown: str,
    *,
    remove_template_placeholders: bool = True,
    allow_unextracted_attachments: bool = False,
) -> MarkdownCleanupResult:
    lines = _flatten_layout(markdown.splitlines())
    sections: list[DocumentSection] = []
    headings: dict[int, str] = {}
    body: list[str] = []
    section_has_evidence = False
    first_line = last_line = 0
    removed_placeholders = removed_items = removed_blocks = 0
    attachment_names: list[str] = []
    embed_names: list[str] = []

    def replace_attachments(text: str, *, separate_lines: bool) -> tuple[str, bool]:
        nonlocal removed_blocks
        remaining, removed_pdfs, has_evidence = _replace_attachments(
            text,
            allow=allow_unextracted_attachments,
            separate_lines=separate_lines,
            attachment_names=attachment_names,
            embed_names=embed_names,
        )
        removed_blocks += removed_pdfs
        return remaining, has_evidence

    def flush() -> None:
        nonlocal section_has_evidence
        if section_has_evidence:
            sections.append(
                DocumentSection(
                    text="\n\n".join(body),
                    heading_path=[headings[level] for level in sorted(headings)],
                    section_reference=f"markdown:lines:{first_line + 1}-{last_line}",
                )
            )
        body.clear()
        section_has_evidence = False

    for block in markdown_blocks("\n".join(lines)):
        if block.kind == "heading":
            flush()
            heading, _ = replace_attachments(
                _strip_user_mentions(block.heading), separate_lines=False,
            )
            headings = {
                level: title for level, title in headings.items() if level < block.heading_level
            }
            if heading.strip():
                headings[block.heading_level] = heading
            continue
        if block.kind == "divider":
            removed_blocks += 1
            continue
        text = block.text
        has_evidence = True
        if block.kind != "code":
            if EMPTY_BLOCK.fullmatch(text.strip()) or EMPTY_MEDIA.fullmatch(text.strip()):
                removed_blocks += 1
                continue
            text = _strip_user_mentions(text)
            text, has_evidence = replace_attachments(text, separate_lines=block.kind == "prose")
            if (
                block.kind == "prose"
                and remove_template_placeholders
                and text.strip() in PLACEHOLDERS
            ):
                removed_placeholders += 1
                continue
            if block.kind == "list":
                text, removed = _remove_empty_items(text)
                removed_items += removed
        if not text.strip():
            continue
        if not body:
            first_line = block.start
        last_line = block.end
        body.append(text.strip("\n"))
        section_has_evidence = section_has_evidence or has_evidence
    flush()
    return MarkdownCleanupResult(
        tuple(sections), removed_placeholders, removed_items, removed_blocks,
        tuple(attachment_names), tuple(embed_names),
    )
