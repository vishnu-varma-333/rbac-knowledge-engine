"""The deterministic gate between a drafted answer and the caller.

It proves provenance, not truth. It does NOT prove that the quote supports the claim: a claim
that negates its quote, or draws a wrong conclusion in words, passes. Any failure rejects the
whole draft, because dropping only the bad claim could return an answer that says the opposite.

What is enforced, for every claim:

- Each citation names a chunk authorized for this request, and its quote is in that chunk.
  Both sides have runs of whitespace replaced by one space and are trimmed; case, punctuation
  and Markdown must match. A quote has at least MIN_QUOTE_CHARS characters and neither starts
  nor ends inside a word, number or hyphenated compound.
- Numbers, and identifiers containing a digit or "_", are whole tokens of the quotes or of the
  cited chunk's title, heading or id. English number words up to billions count as numbers
  (a lone "one" does not). The question may supply names, never a bare number.
- Links (anything with "://", "//host", "www.", "mailto:" and the like, or shaped like a
  domain, which includes dotted config keys and file names) equal a whole link of those
  sources, or are a bare host that a source links to exactly. A quote that stops inside a link
  does not offer the shorter one. javascript:, data: and vbscript: are always refused.
- No Markdown links, images or reference definitions outside code spans, no HTML elements that
  load or link, no invisible format characters. "<...>" appears verbatim in a source.
- Code spans appear verbatim in a source. So does each flag, each word holding "&&", "|", "$x"
  or ">" with its two neighbours, and a known executable (see content.py) with up to
  three following words.

Not enforced, so a claim can still carry it: a command written as plain prose whose executable
is not on the list (including "make", "vault" and "buf", which are also English), arguments
beyond the third word, SQL, a destructive instruction in ordinary words, a link disguised as
"host[.]tld", a unit swapped for another, ordinals and fractions in words, and a right number
attached to the wrong thing.

The checks err towards rejecting. Known false rejections: a converted unit ("2 minutes" for
"120s"), "30s" for "30 seconds", a computed total, "3,000,000" for "3 million", a list number
in the claim, a missing space after a full stop (it looks like a domain), and prose that
follows a command name ("mrdn deploy freeze stops deploys").
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from rbac_domain import QueryOutcome
from rbac_retrieval import RetrievedChunk

from rbac_grounding.content import links, names, rejected_content
from rbac_grounding.matching import cuts, normalise, quote_in
from rbac_grounding.model import Draft, DraftClaim
from rbac_grounding.numbers import spell_out_digits
from rbac_grounding.types import Citation, Claim

MIN_QUOTE_CHARS = 12
MAX_CLAIMS = 10
MAX_CLAIM_CHARS = 600
MAX_CITATIONS_PER_CLAIM = 5

_TOKEN = re.compile(r"(?:(?<![\w-])--)?\w(?:\w|[.\-/:](?=\w))*")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_DIGIT_GROUPS = re.compile(r"\d+(?:[-/:]\d+)+")
_NUMBER_UNIT = re.compile(r"(\d+(?:\.\d+)?)[a-z]+")
_NUMBER_COMPOUND = re.compile(r"(\d+(?:\.\d+)?)(?:-[a-z]+)+")


@dataclass(frozen=True)
class Verdict:
    outcome: QueryOutcome
    claims: tuple[Claim, ...] = ()
    reason: str = "ok"
    """A fixed code for logs. Never contains text from the draft or a document."""


def _tokens(text: str) -> list[str]:
    found: list[str] = []
    for token in _TOKEN.findall(spell_out_digits(_THOUSANDS.sub("", text)).lower()):
        parts = re.split(r"[-/:]", token) if _DIGIT_GROUPS.fullmatch(token) else [token]
        found += [str(int(p)) if p.isdecimal() else p for p in parts]
    return found


def _checkable(token: str) -> bool:
    return any(c.isdigit() for c in token) or "_" in token or token.startswith("--")


def _available(texts: Sequence[str]) -> set[str]:
    """The tokens a source offers, plus the bare number of "30s" or "30-day"."""
    found: set[str] = set()
    for text in texts:
        for token in _tokens(text):
            found.add(token)
            match = _NUMBER_UNIT.fullmatch(token) or _NUMBER_COMPOUND.fullmatch(token)
            if match:
                found.add(match[1])
    return found


def unsupported_terms(claim: str, sources: Sequence[str], question: str = "") -> set[str]:
    """Numbers and identifiers of the claim that the sources do not contain.

    The question may supply names ("RFC-042") but never a bare number, or a leading question
    could vouch for the figure it suggests.
    """
    offered = _available(sources)
    offered |= {t for t in _available([question]) if any(c.isalpha() for c in t)}
    missing = set()
    for token in _tokens(claim):
        if not _checkable(token) or token in offered:
            continue
        compound = _NUMBER_COMPOUND.fullmatch(token)
        if compound and compound[1] in offered:
            continue
        missing.add(token)
    return missing


def _claim(draft: DraftClaim, chunks: Mapping[str, RetrievedChunk], question: str) -> Claim | str:
    """The verified claim, or the code of what is wrong with it."""
    text = draft.text.strip()
    if not text or len(text) > MAX_CLAIM_CHARS:
        return "claim_length"
    if not draft.citations:
        return "uncited_claim"
    if len(draft.citations) > MAX_CITATIONS_PER_CLAIM:
        return "too_many_citations"
    citations: list[Citation] = []
    sources: list[str] = []
    offered: set[str] = set()
    for drafted in draft.citations:
        chunk = chunks.get(drafted.ref)
        if chunk is None:
            return "unknown_ref"
        quote = normalise(drafted.quote)
        if len(quote) < MIN_QUOTE_CHARS:
            return "trivial_quote"
        if not quote_in(quote, normalise(chunk.text)):
            return "quote_not_in_chunk"
        # What the citation itself shows the caller may also name things.
        named = [chunk.title, " > ".join(chunk.heading_path), chunk.doc_id]
        sources += [quote, *named]
        offered |= links(quote, chunk.text).union(*map(names, named))
        citation = Citation(
            doc_id=chunk.doc_id,
            title=chunk.title,
            section_anchor=chunk.section_anchor,
            chunk_id=chunk.chunk_id,
            quote=_verbatim(quote, chunk.text),
            start_line=chunk.start_line,
            end_line=chunk.end_line,
            start_byte=chunk.start_byte,
            end_byte=chunk.end_byte,
        )
        if citation not in citations:
            citations.append(citation)
    if reason := rejected_content(text, sources, offered):
        return reason
    if unsupported_terms(text, sources, question):
        return "unsupported_term"
    return Claim(text=text, citations=tuple(citations))


def _verbatim(quote: str, text: str) -> str:
    """The chunk's own characters for a normalised quote, line breaks included."""
    pattern = r"\s+".join(re.escape(part) for part in quote.split(" "))
    # A match exists: quote_in found it, and \s covers what str.split() splits on.
    for match in re.finditer(f"(?=({pattern}))", text):
        if not (cuts(text, match.start(1)) or cuts(text, match.end(1))):
            return match[1]
    return quote


def verify(draft: Draft, chunks: Mapping[str, RetrievedChunk], question: str) -> Verdict:
    """`chunks` maps each ref of this request's prompt to its authorized chunk."""

    def failed(reason: str) -> Verdict:
        return Verdict(QueryOutcome.CITATION_CHECK_FAILED, reason=reason)

    if draft.status == "insufficient":
        return Verdict(QueryOutcome.ABSTAINED_INSUFFICIENT_EVIDENCE, reason="model_insufficient")
    if not draft.claims:
        return failed("no_claims")
    if len(draft.claims) > MAX_CLAIMS:
        return failed("too_many_claims")
    claims: list[Claim] = []
    for drafted in draft.claims:
        claim = _claim(drafted, chunks, question)
        if isinstance(claim, str):
            return failed(claim)
        claims.append(claim)
    if draft.status == "answered":
        return Verdict(QueryOutcome.ANSWERED, tuple(claims))
    if len({c.doc_id for claim in claims for c in claim.citations}) < 2:
        return failed("one_sided_conflict")
    return Verdict(QueryOutcome.ABSTAINED_CONFLICTING_SOURCES, tuple(claims))
