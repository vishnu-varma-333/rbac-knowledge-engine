"""The OpenAI Responses API with a strict JSON schema. No tools, nothing stored, no retries.

The key is read from OPENAI_API_KEY only. The endpoint is fixed here, so that a stray
OPENAI_BASE_URL cannot send document text elsewhere. Errors are reduced to a type and a
status: the SDK's own messages can quote the request.
"""

import os
from contextlib import suppress
from typing import Any

import openai
from openai.types.responses import Response
from pydantic import ValidationError

from rbac_grounding.model import (
    AnswerUnavailable,
    Draft,
    ModelOutput,
    OutputRejected,
    Prompt,
    Usage,
)

DEFAULT_MODEL = "gpt-6-luna"
BASE_URL = "https://api.openai.com/v1"
MAX_OUTPUT_TOKENS = 2000
"""Includes reasoning tokens. A reply cut off here is rejected, not repaired."""


def draft_schema() -> dict[str, Any]:
    """Pydantic's schema already meets strict mode: no defaults, no extra properties."""
    return Draft.model_json_schema()


class OpenAIAnswerModel:
    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        *,
        reasoning_effort: str = "low",
        max_output_tokens: int = MAX_OUTPUT_TOKENS,
        timeout_s: float = 30.0,
        client: openai.AsyncOpenAI | None = None,
    ) -> None:
        if client is None:
            key = os.environ.get("OPENAI_API_KEY")
            if not key:
                raise AnswerUnavailable("OPENAI_API_KEY is not set")
            client = openai.AsyncOpenAI(
                api_key=key, base_url=BASE_URL, timeout=timeout_s, max_retries=0
            )
        self._client = client
        self._model = model
        self._effort = reasoning_effort
        self.max_output_tokens = max_output_tokens

    @property
    def id(self) -> str:
        return self._model

    async def close(self) -> None:
        await self._client.close()

    def request(self, prompt: Prompt) -> dict[str, Any]:
        """Everything sent. Note what is absent: tools, ids of the caller, stored state."""
        return {
            "model": self._model,
            "instructions": prompt.system,
            "input": prompt.user,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "grounded_answer",
                    "strict": True,
                    "schema": draft_schema(),
                }
            },
            "max_output_tokens": self.max_output_tokens,
            "reasoning": {"effort": self._effort},
            "store": False,
            # pricing.py holds standard-tier prices; "auto" would follow the project setting.
            "service_tier": "default",
            # Without a breakpoint, explicit mode writes no cache: no surcharge, no copy kept.
            "prompt_cache_options": {"mode": "explicit"},
        }

    async def generate(self, prompt: Prompt) -> ModelOutput:
        failure = None
        response: Response | None = None
        try:
            response = await self._client.responses.create(**self.request(prompt))
        except openai.APIStatusError as error:
            failure = f"{type(error).__name__} {error.status_code}"
        except Exception as error:
            failure = type(error).__name__
        if response is None:
            raise AnswerUnavailable(f"model request failed: {failure}")
        return _read(response)


def _usage(response: Response) -> Usage | None:
    usage = response.usage
    if usage is None:
        return None
    details = usage.input_tokens_details
    return Usage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cached_tokens=getattr(details, "cached_tokens", 0) or 0,
        cache_write_tokens=getattr(details, "cache_write_tokens", 0) or 0,
    )


def _read(response: Response) -> ModelOutput:
    usage = _usage(response)
    if response.status != "completed":
        raise OutputRejected(f"response_{response.status}", usage)
    texts: list[str] = []
    for item in response.output:
        if item.type != "message" or getattr(item, "phase", None) not in (None, "final_answer"):
            continue
        for part in item.content:
            if part.type == "refusal":
                raise OutputRejected("refusal", usage)
            texts.append(part.text)
    draft = None
    with suppress(ValidationError):
        draft = Draft.model_validate_json("".join(texts))
    if draft is None:
        raise OutputRejected("malformed_draft", usage)
    if usage is None:
        raise OutputRejected("no_usage")
    return ModelOutput(draft=draft, usage=usage)
