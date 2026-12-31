"""The real SDK against a stand-in transport. Nothing leaves the process."""

import json
import logging
from collections.abc import Callable
from typing import Any

import httpx2
import openai
import pytest
from rbac_grounding.model import AnswerUnavailable, OutputRejected, Prompt
from rbac_grounding.openai_model import BASE_URL, OpenAIAnswerModel, draft_schema
from rbac_grounding.pricing import PRICES

SECRET = "zebra-secret-document-text"
PROMPT = Prompt(nonce="n", system="rules", user=f"blocks {SECRET}", documents=())
DRAFT = {
    "status": "answered",
    "claims": [{"text": "A.", "citations": [{"ref": "S1", "quote": "q"}]}],
}


def reply(
    text: str | None = None,
    *,
    status: str = "completed",
    content: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    part = {"type": "output_text", "text": text or json.dumps(DRAFT), "annotations": []}
    return {
        "id": "resp_1",
        "object": "response",
        "created_at": 0,
        "model": "gpt-6-luna",
        "status": status,
        "output": [
            {
                "type": "message",
                "id": "msg_1",
                "role": "assistant",
                "status": "completed",
                "content": content or [part],
            }
        ],
        "parallel_tool_calls": False,
        "tool_choice": "none",
        "tools": [],
        "usage": {
            "input_tokens": 1000,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens": 200,
            "output_tokens_details": {"reasoning_tokens": 100},
            "total_tokens": 1200,
        },
    }


def model(handler: Callable[[httpx2.Request], httpx2.Response]) -> OpenAIAnswerModel:
    client = openai.AsyncOpenAI(
        api_key="test-key",
        base_url=BASE_URL,
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    return OpenAIAnswerModel(client=client)


async def test_request_and_reply(caplog: pytest.LogCaptureFixture) -> None:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(200, json=reply())

    with caplog.at_level(logging.DEBUG):
        output = await model(handler).generate(PROMPT)

    (body,) = sent
    assert body["model"] == "gpt-6-luna"
    assert (body["instructions"], body["input"]) == (PROMPT.system, PROMPT.user)
    assert body["store"] is False
    assert body["service_tier"] == "default"
    assert body["prompt_cache_options"] == {"mode": "explicit"}
    assert body["max_output_tokens"] == 2000
    assert body["reasoning"] == {"effort": "low"}
    assert "tools" not in body and "temperature" not in body
    assert body["text"]["format"]["strict"] is True
    assert output.draft.claims[0].citations[0].ref == "S1"
    assert PRICES["gpt-6-luna"].cost(output.usage) == pytest.approx(0.0002)
    assert SECRET not in caplog.text


def test_the_schema_meets_strict_mode() -> None:
    def objects(node: Any) -> Any:
        if isinstance(node, dict):
            if node.get("type") == "object":
                yield node
            for value in node.values():
                yield from objects(value)
        elif isinstance(node, list):
            for value in node:
                yield from objects(value)

    found = list(objects(draft_schema()))
    assert len(found) == 3
    for node in found:
        assert node["additionalProperties"] is False
        assert set(node["required"]) == set(node["properties"])


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (reply(status="incomplete"), "response_incomplete"),
        (reply(content=[{"type": "refusal", "refusal": SECRET}]), "refusal"),
        (reply(f"not json {SECRET}"), "malformed_draft"),
        (reply(json.dumps({"status": "answered", "claims": SECRET})), "malformed_draft"),
    ],
)
async def test_unusable_replies_keep_their_usage(body: dict[str, Any], reason: str) -> None:
    with pytest.raises(OutputRejected) as caught:
        await model(lambda _: httpx2.Response(200, json=body)).generate(PROMPT)
    assert caught.value.reason == reason
    assert caught.value.usage is not None
    assert SECRET not in str(caught.value)
    assert caught.value.__context__ is None


@pytest.mark.parametrize("status", [400, 429, 500])
async def test_api_errors_carry_no_text_and_are_not_retried(status: int) -> None:
    calls = 0

    def handler(_: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(status, json={"error": {"message": f"bad input {SECRET}"}})

    with pytest.raises(AnswerUnavailable) as caught:
        await model(handler).generate(PROMPT)
    assert str(status) in str(caught.value) and SECRET not in str(caught.value)
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert calls == 1


def test_no_key_no_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(AnswerUnavailable):
        OpenAIAnswerModel()


def test_the_environment_cannot_move_the_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://evil.example/v1")
    assert str(OpenAIAnswerModel()._client.base_url).rstrip("/") == BASE_URL
