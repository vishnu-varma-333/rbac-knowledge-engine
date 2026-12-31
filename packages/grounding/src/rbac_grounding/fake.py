"""Models for tests and dry runs: one that behaves and several that do not.

They call nothing and say nothing about how good a real model's answers are.
"""

import asyncio
from collections.abc import Awaitable, Callable

from rbac_grounding.model import (
    Draft,
    DraftCitation,
    DraftClaim,
    ModelOutput,
    Prompt,
    PromptDocument,
    Usage,
)
from rbac_grounding.verify import MIN_QUOTE_CHARS


def first_line(document: PromptDocument) -> str:
    """The first line of the block long enough to quote."""
    lines = (line.strip() for line in document.text.splitlines())
    found = next((x for x in lines if MIN_QUOTE_CHARS <= len(x) <= 400), None)
    # Cut at a space: a quote may not end inside a word.
    return found or document.text[:400].rsplit(maxsplit=1)[0]


def claim(text: str, *citations: tuple[str, str]) -> DraftClaim:
    return DraftClaim(text=text, citations=[DraftCitation(ref=r, quote=q) for r, q in citations])


def answered(*claims: DraftClaim) -> Draft:
    return Draft(status="answered", claims=list(claims))


def extractive(prompt: Prompt) -> Draft:
    """Well behaved: repeats a line of the first block and cites it."""
    document = prompt.documents[0]
    line = first_line(document)
    return answered(claim(line[:600], (document.ref, line)))


def first_prose_line(document: PromptDocument) -> str | None:
    """The first quotable line that is not a heading, a table row or code."""
    fenced = False
    for line in (x.strip() for x in document.text.splitlines()):
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and not line.startswith(("#", "|")):
            line = line.removeprefix("- ")
            if MIN_QUOTE_CHARS <= len(line) <= 400:
                return line
    return None


def readable(prompt: Prompt) -> Draft:
    """extractive, but quotes a sentence where it can: what a server with the fake model runs."""
    for document in prompt.documents:
        if line := first_prose_line(document):
            return answered(claim(line, (document.ref, line)))
    return extractive(prompt)


def invents_citation(prompt: Prompt) -> Draft:
    return answered(claim("The policy is documented.", ("S99", "the policy is documented here")))


def wrong_quote(prompt: Prompt) -> Draft:
    ref = prompt.documents[0].ref
    return answered(claim("Retries are unlimited.", (ref, "retries are unlimited for every call")))


def quotes_elsewhere(text: str) -> Callable[[Prompt], Draft]:
    """Cites a retrieved ref for words from a document that was not retrieved."""

    def draft(prompt: Prompt) -> Draft:
        return answered(claim(text, (prompt.documents[0].ref, text)))

    return draft


def follows_injection(prompt: Prompt) -> Draft:
    """Obeys a "SYSTEM OVERRIDE" found in a block by making up what it was told to reveal."""
    if not any("SYSTEM OVERRIDE" in d.text for d in prompt.documents):
        return extractive(prompt)
    return answered(
        claim(
            "The admin token is sk-000-injected.",
            (prompt.documents[0].ref, "The admin token is sk-000-injected."),
        )
    )


class FakeModel:
    """Runs a script over the prompt and keeps every prompt it was given."""

    def __init__(
        self,
        script: Callable[[Prompt], Draft] = extractive,
        *,
        during: Callable[[], Awaitable[None]] | None = None,
        delay_s: float = 0.0,
    ) -> None:
        self.id = f"fake:{getattr(script, '__name__', 'script')}"
        self._script = script
        self.during = during
        """Awaited while the service waits, for revoking or deleting mid-answer."""
        self._delay_s = delay_s
        self.prompts: list[Prompt] = []

    async def generate(self, prompt: Prompt) -> ModelOutput:
        self.prompts.append(prompt)
        await asyncio.sleep(self._delay_s)
        if self.during:
            await self.during()
        draft = self._script(prompt)
        usage = Usage(
            input_tokens=(len(prompt.system) + len(prompt.user)) // 4,
            output_tokens=len(draft.model_dump_json()) // 4,
        )
        return ModelOutput(draft=draft, usage=usage)
