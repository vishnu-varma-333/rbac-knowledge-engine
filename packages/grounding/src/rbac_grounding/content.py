"""What a claim may contain that a reader could click or run: links, markup and commands.

Everything here compares whole things. A substring test would let a source's
"status.example.com.internal" vouch for "status.example.com".
"""

import re
import unicodedata
from collections.abc import Sequence

from rbac_grounding.matching import normalise, quote_in

_RUN = re.compile(r"[^\s<>`]+")
_PARTS = re.compile(r"[^()\[\]{}\"'|,=]+")
_URLISH = re.compile(r"://|^//|^\\\\|^www\.|[^\W\d_]{2}/", re.IGNORECASE)
_EDGE = ".,;:!?*"
_WRAP = _EDGE + "()[]{}\"'|"
_ASSIGNMENT = re.compile(r"^[\w-]+=[\"']?(?=[a-z]+://)")
_DOMAIN = re.compile(r"(?<![\w-])(?:[\w-]+\.)+[^\W\d_]{2,}(?![\w-])")
_SCHEME = re.compile(r"(?:mailto|tel|sms|file|magnet|ssh):.", re.IGNORECASE)
_ACTIVE = re.compile(r"(?<![\w-])(?:javascript|vbscript|data):\S", re.IGNORECASE)
_MARKDOWN = re.compile(r"\]\(|\]\[|!\[|^\s*\[[^\]]*\]:", re.MULTILINE)
_HTML = re.compile(
    r"<\s*/?\s*(?:a|img|script|iframe|svg|object|embed|link|meta|style|form|base)\b", re.IGNORECASE
)
_ANGLE = re.compile(r"<[^\s<>][^<>\n]*>")
_CODE = re.compile(r"`+([^`]+)`+")
_FLAG = re.compile(r"(?<![\w-])--?[A-Za-z][\w-]*")
_SHELL = re.compile(r"&&|\||\$[({\w]|>")

_TOOLS = frozenset(
    [
        "aws",
        "bash",
        "chmod",
        "chown",
        "curl",
        "dd",
        "docker",
        "git",
        "helm",
        "kafka-consumer-groups",
        "mkfs",
        "mrdn",
        "psql",
        "redis-cli",
        "rm",
        "sudo",
        "terraform",
        "vacuumdb",
        "wget",
    ]
)
"""Executables, matched in lower case; any name ending in "ctl" counts too."""
_PROSE = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "before",
        "after",
        "but",
        "by",
        "can",
        "command",
        "commands",
        "does",
        "for",
        "from",
        "has",
        "have",
        "if",
        "in",
        "is",
        "it",
        "its",
        "must",
        "no",
        "not",
        "of",
        "on",
        "only",
        "or",
        "should",
        "so",
        "than",
        "that",
        "the",
        "then",
        "to",
        "was",
        "were",
        "when",
        "which",
        "will",
        "with",
    ]
)
_COMMAND_WORDS = 3


def _runs(text: str) -> set[str]:
    """The link-like words of a text.

    Something with a scheme or a path is taken whole, brackets and all: a linkifier may, and
    "https://ok.example/a(../../elsewhere" must not pass as "https://ok.example/a". Other words
    are split at punctuation, so that a call like "context.WithTimeout(ctx" gives its name.
    """
    found = set()
    for word in _RUN.findall(unicodedata.normalize("NFKC", text)):
        for run in word.split("]("):
            run = _ASSIGNMENT.sub("", run.strip(_WRAP))
            parts = [run] if _URLISH.search(run) and _is_link(run) else _PARTS.findall(run)
            found |= {p for p in (part.strip(_EDGE) for part in parts) if _is_link(p)}
    return found


def _is_link(run: str) -> bool:
    return (
        "://" in run
        or (len(run) > 2 and run.startswith(("//", "\\\\")))
        or run.lower().startswith("www.")
        or bool(_DOMAIN.search(run) or _SCHEME.match(run))
    )


def links(quote: str, chunk_text: str) -> set[str]:
    """The links of a quote that are whole in the chunk too: a quote may stop halfway one."""
    return _runs(quote) & _runs(chunk_text)


def names(text: str) -> set[str]:
    """The links of a title, heading or id."""
    return _runs(text)


def _link_known(link: str, offered: set[str]) -> bool:
    if link in offered:
        return True
    if "/" in link:
        return False
    # A bare host may be named if a source links to exactly that host.
    hosts = {re.split(r"[/?#]", o.split("://", 1)[1])[0] for o in offered if "://" in o}
    bare = {o for o in offered if "/" not in o}
    return link.casefold() in {h.casefold() for h in hosts | bare}


def _words(text: str) -> list[str]:
    return text.replace("`", " ").split()


def _phrase_in(phrase: str, sources: Sequence[str]) -> bool:
    phrase = phrase.rstrip(_EDGE + ")")
    return any(quote_in(phrase, " ".join(_words(s))) for s in sources)


def _commands_known(claim: str, sources: Sequence[str]) -> bool:
    words = _words(claim)
    for at, word in enumerate(words):
        word = word.lstrip("(")
        if word not in _TOOLS and not (word.endswith("ctl") and word.islower()):
            continue
        phrase = [word]
        for following in words[at + 1 : at + 1 + _COMMAND_WORDS]:
            if following.strip(_EDGE + "()").lower() in _PROSE:
                break
            phrase.append(following)
            if following[-1] in _EDGE + ")":
                break
        if len(phrase) > 1 and not _phrase_in(" ".join(phrase), sources):
            return False
    rest = _words(_ANGLE.sub("x", claim))
    original = _words(claim)
    # Placeholders hold no spaces in practice; if one does, the windows would not line up.
    if len(rest) != len(original):
        rest = original
    for at, word in enumerate(rest):
        if _SHELL.search(word) and not _phrase_in(
            " ".join(original[max(at - 1, 0) : at + 2]), sources
        ):
            return False
    return True


def rejected_content(claim: str, sources: Sequence[str], offered_links: set[str]) -> str | None:
    """A reason code, or None. `sources` are the quotes and names of the cited chunks."""
    if any(unicodedata.category(c) == "Cf" for c in claim) or claim.count("`") % 2:
        return "markup"
    plain = [normalise(s) for s in sources]
    for span in _CODE.findall(claim):
        span = normalise(span)
        if span and not any(quote_in(span, s) for s in plain):
            return "unsupported_code"
    prose = _CODE.sub(" ", claim)
    if _MARKDOWN.search(prose) or _HTML.search(claim) or _ACTIVE.search(claim):
        return "markup"
    if any(not any(span in s for s in plain) for span in _ANGLE.findall(claim)):
        return "markup"
    if any(not _link_known(link, offered_links) for link in _runs(claim)):
        return "unsupported_link"
    flags = {flag for s in plain for flag in _FLAG.findall(s)}
    if not set(_FLAG.findall(claim)) <= flags or not _commands_known(claim, plain):
        return "unsupported_command"
    return None
