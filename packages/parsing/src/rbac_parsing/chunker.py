"""Heading-tree chunker.

markdown-it decides where blocks and headings are, in lines. Every chunk is then cut from
the original source by line offsets, so nothing is ever re-rendered or normalised.
"""

import json
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field

from markdown_it import MarkdownIt
from markdown_it.token import Token
from rbac_domain import Chunk, DocumentSource

from rbac_parsing.anchors import section_anchor

PARSER_VERSION: str = "2"
"""Bump on any change that can alter chunk boundaries, anchors or ids."""

_PREAMBLE = "preamble"
_BOM = "\ufeff"
_NEWLINE = re.compile(r"\r\n|\r|\n")
_YAML_KEY = re.compile(r"[^\s:#][^:]*:(\s|$)")
_ATOMIC = frozenset({"fence", "code_block", "table_open", "html_block"})
"""Blocks with no inner block boundaries: when too big they are cut between lines."""
_ID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://rbac-knowledge-engine/chunk")


@dataclass
class _Block:
    """A block and the blocks inside it, as a half-open range of 0-based lines."""

    start: int
    end: int
    atomic: bool = False
    children: list["_Block"] = field(default_factory=list)


@dataclass(frozen=True)
class _Section:
    start: int
    end: int
    anchor: str
    heading_path: tuple[str, ...]


@dataclass(frozen=True)
class _Heading:
    line: int
    level: int
    text: str


class _Source:
    """Line-addressed view of the untouched content."""

    def __init__(self, content: str) -> None:
        self.content = content
        self.starts: list[int] = []
        self.lines: list[str] = []
        position = 0
        for newline in _NEWLINE.finditer(content):
            self.starts.append(position)
            self.lines.append(content[position : newline.start()])
            position = newline.end()
        if position < len(content):
            self.starts.append(position)
            self.lines.append(content[position:])

        count = len(self.lines)
        # For each line: the nearest non-blank line at or after it, and at or before it.
        self._next = [count] * (count + 1)
        for index in range(count - 1, -1, -1):
            self._next[index] = index if self.lines[index].strip() else self._next[index + 1]
        self._previous: list[int] = []
        last = -1
        for index, line in enumerate(self.lines):
            last = index if line.strip() else last
            self._previous.append(last)

    def trim(self, start: int, end: int) -> tuple[int, int] | None:
        """First and last non-blank line in [start, end), or None if all are blank."""
        first = self._next[start]
        if first >= end:
            return None
        return first, self._previous[end - 1]

    def offsets(self, first: int, last: int) -> tuple[int, int]:
        """Characters from the start of line `first` to the last visible one of line `last`."""
        return self.starts[first], self.starts[last] + len(self.lines[last].rstrip())

    def size(self, start: int, end: int) -> int:
        trimmed = self.trim(start, end)
        if trimmed is None:
            return 0
        begin, stop = self.offsets(*trimmed)
        return stop - begin


def _front_matter_end(lines: list[str]) -> int:
    """Number of lines taken by a leading YAML front matter block, else 0.

    Every line inside must look like YAML and at least one must be a "key:", so that a
    document that merely opens with a thematic break does not lose its headings.
    """
    if not lines or lines[0].removeprefix(_BOM).rstrip() != "---":
        return 0
    has_key = False
    for index in range(1, len(lines)):
        line = lines[index]
        if line.rstrip() in ("---", "..."):
            return index + 1 if has_key else 0
        if line.startswith("#") and not lines[index - 1].strip():
            return 0  # after a blank line this reads as a heading, not a YAML comment
        if _YAML_KEY.match(line):
            has_key = True
        elif line.strip() and not line.startswith(("#", " ", "\t", "- ")):
            return 0
    return 0


def _parse(source: _Source) -> list[Token]:
    """Tokens whose line numbers match `source.lines`."""
    skipped = _front_matter_end(source.lines)
    lines = [""] * skipped + source.lines[skipped:]
    if lines:
        lines[0] = lines[0].removeprefix(_BOM)
    return MarkdownIt("commonmark").enable("table").parse("\n".join(lines))


def _plain_text(inline: Token) -> str:
    """A heading as a reader sees it: no emphasis, link targets or HTML."""
    parts: list[str] = []
    for child in inline.children or []:
        if child.type in ("text", "text_special", "code_inline"):
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
        elif child.type == "image":
            parts.append(_plain_text(child))
    return "".join(parts).strip()


def _headings(tokens: list[Token]) -> Iterator[_Heading]:
    """Top-level headings only: one quoted or listed does not open a section."""
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and token.level == 0 and token.map:
            yield _Heading(token.map[0], int(token.tag[1]), _plain_text(tokens[index + 1]))


def _blocks(tokens: list[Token], line_count: int) -> list[_Block]:
    """The top-level blocks, each holding its nested blocks."""
    root = _Block(0, line_count)
    stack = [root]
    for token in tokens:
        if token.nesting == -1:
            stack.pop()
            continue
        parent = stack[-1]
        block = parent
        if token.map:
            block = _Block(token.map[0], min(token.map[1], line_count), token.type in _ATOMIC)
            parent.children.append(block)
        if token.nesting == 1:
            # An unmapped container passes its children up to its parent.
            stack.append(block)
    return root.children


def _sections(source: _Source, headings: list[_Heading]) -> list[_Section]:
    count = len(source.lines)
    first = headings[0].line if headings else count
    sections: list[_Section] = []
    used: set[str] = set()
    if "".join(source.lines[:first]).replace(_BOM, "").strip() or not headings:
        sections.append(_Section(0, first, _PREAMBLE, ()))
        used.add(_PREAMBLE)

    next_suffix: dict[str, int] = {}
    path: list[_Heading] = []
    for index, heading in enumerate(headings):
        while path and path[-1].level >= heading.level:
            path.pop()
        path.append(heading)

        slug = section_anchor(heading.text)
        anchor = slug
        number = next_suffix.get(slug, 2)
        while anchor in used:
            anchor = f"{slug}-{number}"
            number += 1
        next_suffix[slug] = number
        used.add(anchor)

        # With no preamble, the first section also takes whatever precedes its heading.
        start = heading.line if sections else 0
        end = headings[index + 1].line if index + 1 < len(headings) else count
        sections.append(_Section(start, end, anchor, tuple(item.text for item in path)))
    return sections


def _pieces(source: _Source, block: _Block, max_chars: int) -> Iterator[tuple[int, int]]:
    """Line ranges that cover `block` and may each be separated from their neighbours.

    A block that fits stays whole. A bigger one opens into its children, and lines that
    belong to no child (or to a block with none) stand alone.
    """
    if source.size(block.start, block.end) <= max_chars:
        yield block.start, block.end
        return
    cursor = block.start
    for child in [] if block.atomic else block.children:
        if child.start < cursor or child.end > block.end:
            continue
        yield from ((line, line + 1) for line in range(cursor, child.start))
        yield from _pieces(source, child, max_chars)
        cursor = child.end
    yield from ((line, line + 1) for line in range(cursor, block.end))


def _split(source: _Source, section: _Block, max_chars: int) -> Iterator[tuple[int, int]]:
    """Greedily packs adjacent pieces; yields (first, last) non-blank lines of each chunk.

    Only a single line longer than `max_chars` can make a chunk exceed it.
    """
    start: int | None = None
    end = 0
    for piece_start, piece_end in _pieces(source, section, max_chars):
        if source.trim(piece_start, piece_end) is None:
            continue
        if start is not None and source.size(start, piece_end) > max_chars:
            trimmed = source.trim(start, end)
            if trimmed:
                yield trimmed
            start = None
        if start is None:
            start = piece_start
        end = piece_end
    if start is not None:
        trimmed = source.trim(start, end)
        if trimmed:
            yield trimmed


def _chunk_id(doc: DocumentSource, anchor: str, part: int) -> str:
    return str(uuid.uuid5(_ID_NAMESPACE, json.dumps([doc.tenant_id, doc.doc_id, anchor, part])))


def chunk_document(doc: DocumentSource, max_chars: int = 1600) -> tuple[Chunk, ...]:
    """Chunks in document order, together covering every non-whitespace character.

    A chunk belongs to exactly one section. `max_chars` is a target: lines are never
    cut, so one very long line yields one oversized chunk.
    """
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    source = _Source(doc.content)
    tokens = _parse(source)
    top_level = _blocks(tokens, len(source.lines))
    chunks: list[Chunk] = []
    cursor = 0
    # Byte offsets are counted forwards from the last chunk, so the text is encoded once.
    counted_chars = counted_bytes = 0
    for section in _sections(source, list(_headings(tokens))):
        children: list[_Block] = []
        while cursor < len(top_level) and top_level[cursor].start < section.end:
            children.append(top_level[cursor])
            cursor += 1
        root = _Block(section.start, section.end, children=children)
        for part, (first, last) in enumerate(_split(source, root, max_chars)):
            start_char, end_char = source.offsets(first, last)
            text = doc.content[start_char:end_char]
            start_byte = counted_bytes + len(doc.content[counted_chars:start_char].encode())
            counted_chars, counted_bytes = end_char, start_byte + len(text.encode())
            chunks.append(
                Chunk(
                    chunk_id=_chunk_id(doc, section.anchor, part),
                    tenant_id=doc.tenant_id,
                    doc_id=doc.doc_id,
                    section_anchor=section.anchor,
                    heading_path=section.heading_path,
                    ordinal=len(chunks),
                    text=text,
                    start_char=start_char,
                    end_char=end_char,
                    start_line=first + 1,
                    end_line=last + 1,
                    start_byte=start_byte,
                    end_byte=counted_bytes,
                )
            )
    return tuple(chunks)
