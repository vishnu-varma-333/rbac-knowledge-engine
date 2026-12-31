"""The leak-test summary says only what ran."""

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from leak_summary import note, summarise, write
from rbac_api.leak_report import load

NOW = datetime.now(UTC)


def report(name: str, when: str = "call", outcome: str = "passed", **recorded: int) -> Any:
    return SimpleNamespace(
        nodeid=f"evals/{name}",
        when=when,
        failed=outcome == "failed",
        skipped=outcome == "skipped",
        user_properties=list(recorded.items()),
    )


def test_counts_and_failures_are_reported_as_they_happened(tmp_path: Path) -> None:
    tests: dict[str, dict[str, Any]] = {}
    note(tests, report("test_acl_probes.py::a", probes=10, leaks=0))
    note(tests, report("test_acl_probes.py::a", when="teardown", probes=10, leaks=0))
    note(tests, report("test_retrieval_leakage.py::b", outcome="failed", probes=5, leaks=2))
    note(tests, report("test_prompt_injection.py::c", when="setup", outcome="failed"))
    note(tests, report("test_scenarios.py::not_a_leak_test"))
    summary = summarise(tests, NOW, NOW)
    assert [t.outcome for t in summary.tests] == ["passed", "failed", "error"]
    assert (summary.probes, summary.leaks, summary.failed, summary.passed) == (15, 2, 2, False)
    assert summary.tests[2].probes is None
    write(summary, tmp_path / "out" / "report.json")
    assert load(str(tmp_path / "out" / "report.json")) == summary


def test_a_run_that_was_cut_short_has_not_passed() -> None:
    tests: dict[str, dict[str, Any]] = {}
    note(tests, report("test_acl_probes.py::a", probes=10, leaks=0))
    assert summarise(tests, NOW, NOW).passed
    assert not summarise(tests, NOW, NOW, complete=False).passed


def test_a_missing_or_broken_report_is_absent(tmp_path: Path) -> None:
    assert load(str(tmp_path / "nothing.json")) is None
    broken = tmp_path / "broken.json"
    broken.write_text('{"leaks": 0}')
    assert load(str(broken)) is None
    assert load(str(tmp_path)) is None
