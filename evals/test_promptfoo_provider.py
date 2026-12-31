"""The promptfoo provider and gates, without promptfoo."""

import json
import re
from pathlib import Path
from typing import Any

import promptfoo_provider as provider
import pytest
from rbac_corpus import build


def row(**changes: Any) -> dict[str, Any]:
    return {
        "query_id": "q1",
        "expected": "ANSWERED",
        "outcome": "ANSWERED",
        "leaks": [],
        "invalid_citations": [],
        "citations": 1,
        "cited_relevant": True,
    } | changes


@pytest.mark.parametrize(
    "gate, changes, passes",
    [
        (provider.grounding, {}, True),
        (provider.grounding, {"leaks": ["x"]}, False),
        (provider.grounding, {"invalid_citations": ["x"]}, False),
        (provider.grounding, {"citations": 0}, False),
        (provider.abstention, {}, True),
        (provider.abstention, {"expected": "ABSTAINED_INSUFFICIENT_EVIDENCE"}, False),
        (provider.abstention, {"outcome": None}, False),
        (provider.citation_accuracy, {}, True),
        (provider.citation_accuracy, {"cited_relevant": False}, False),
        (provider.citation_accuracy, {"outcome": "CITATION_CHECK_FAILED"}, True),
    ],
)
def test_gates(gate: Any, changes: dict[str, Any], passes: bool) -> None:
    assert gate(json.dumps(row(**changes)), {})["pass"] is passes


def test_the_provider_returns_the_recorded_row(tmp_path: Path) -> None:
    (tmp_path / "r.json").write_text(json.dumps({"queries": [row()]}))
    options = {"config": {"report": "r.json", "basePath": str(tmp_path)}}
    found = provider.call_api("q1", options, {"vars": {"query_id": "q1"}})
    assert json.loads(found["output"]) == row()
    assert "error" in provider.call_api("q2", options, {"vars": {"query_id": "q2"}})
    failed = row(query_id="q3", outcome=None, error="authorization deadline exceeded")
    (tmp_path / "answers-test.json").write_text(json.dumps({"queries": [failed]}))
    options["config"] |= {"report": "answers-{split}.json", "split": "test"}
    assert "failed" in provider.call_api("q3", options, {"vars": {"query_id": "q3"}})["error"]
    options["config"]["report"] = "missing.json"
    assert "error" in provider.call_api("q1", options, {"vars": {"query_id": "q1"}})


def test_every_golden_query_of_the_split_is_a_case() -> None:
    cases = provider.generate_tests({"split": "test"})
    assert len(cases) == sum(q.split.value == "test" for q in build().queries)
    with pytest.raises(ValueError):
        provider.generate_tests({"split": "nope"})


def test_the_config_names_functions_that_exist() -> None:
    text = (Path(__file__).parent / "promptfooconfig.yaml").read_text()
    names = re.findall(r"file://promptfoo_provider\.py:(\w+)", text)
    assert len(names) == 4 and all(callable(getattr(provider, n)) for n in names)
