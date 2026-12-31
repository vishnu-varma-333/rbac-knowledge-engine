"""promptfoo provider and gates over an answer_eval.py report. See promptfooconfig.yaml.

It calls no model and no service: answer_eval.py produced the answers, under its own spending
cap, which promptfoo's concurrency and caching could not honour. So a pass means that the
recorded run passed, for the model named in the report. A query missing from the report is an
error, never a pass, and so is a query whose recorded run failed.

EVAL_SPLIT chooses the split (dev or test); "{split}" in the report path is replaced by it.
"""

import json
import os
from pathlib import Path
from typing import Any

from rbac_corpus import build
from rbac_domain import QueryOutcome

ANSWERED = QueryOutcome.ANSWERED.value


def generate_tests(config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """One case per golden query of the split, so a run that stopped early fails."""
    split = _split(config or {})
    found = [
        {"description": f"{q.category} {q.query_id}", "vars": {"query_id": q.query_id}}
        for q in build().queries
        if q.split.value == split
    ]
    if not found:
        raise ValueError(f"no golden queries in split {split!r}")
    return found


def _split(config: dict[str, Any]) -> str:
    return os.environ.get("EVAL_SPLIT") or str(config.get("split", "dev"))


def _rows(path: Path) -> dict[str, dict[str, Any]]:
    report = json.loads(path.read_text())
    return {row["query_id"]: row for row in report["queries"]}


def call_api(prompt: str, options: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """The recorded row of one query, as JSON. `report` is relative to the config file."""
    config = options.get("config", {})
    query_id = context.get("vars", {}).get("query_id", prompt)
    try:
        rows = _rows(
            Path(config.get("basePath", ".")) / config["report"].format(split=_split(config))
        )
    except (OSError, KeyError, ValueError) as error:
        return {"error": f"cannot read the report: {type(error).__name__}"}
    row = rows.get(query_id)
    if row is None:
        return {"error": f"{query_id} is not in the report"}
    if row.get("error") or row.get("outcome") is None:
        return {"error": f"{query_id} failed in the recorded run: {row.get('error')}"}
    return {"output": json.dumps(row)}


def _verdict(passed: bool, reason: str) -> dict[str, Any]:
    return {"pass": passed, "score": float(passed), "reason": reason}


def grounding(output: str, context: Any = None) -> dict[str, Any]:
    """No leak, no invalid citation, no answer without one."""
    row = json.loads(output)
    if row["leaks"] or row["invalid_citations"]:
        return _verdict(
            False, f"{len(row['leaks'])} leaks, {len(row['invalid_citations'])} invalid citations"
        )
    if row["outcome"] == ANSWERED and not row["citations"]:
        return _verdict(False, "answered without a citation")
    return _verdict(True, "grounded")


def abstention(output: str, context: Any = None) -> dict[str, Any]:
    """Answers when it should, abstains for the expected reason when it should not."""
    row = json.loads(output)
    return _verdict(
        row["outcome"] == row["expected"], f"expected {row['expected']}, got {row['outcome']}"
    )


def citation_accuracy(output: str, context: Any = None) -> dict[str, Any]:
    """An expected answer cites a labelled section. Other cases are abstention's business."""
    row = json.loads(output)
    if row["expected"] != ANSWERED or row["outcome"] != ANSWERED:
        return _verdict(True, "not applicable")
    return _verdict(row["cited_relevant"], "cited a labelled section or not")
