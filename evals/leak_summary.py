"""Writes what the leak tests did to the file GET /audit reads (rbac_api.leak_report).

Only the outcomes pytest reports and the counts the tests record with record_property("probes")
and record_property("leaks"). Nothing is written when no leak test ran. A partial run replaces
the previous file, lists only what ran and is never reported as passed.
"""

import os
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from rbac_api.leak_report import LeakReport, LeakTest

MODULES = (
    "test_acl_leakage.py",
    "test_retrieval_leakage.py",
    "test_acl_probes.py",
    "test_prompt_injection.py",
)
SCOPE = "leak tests over the sample corpus with fake embedder, reranker and answer model"
DEFAULT = Path(__file__).parent / "out" / "leak-report.json"

_tests: dict[str, dict[str, Any]] = {}
_started: list[datetime] = []


def note(tests: dict[str, dict[str, Any]], report: Any) -> None:
    """Folds one setup, call or teardown report into the test's entry."""
    name = report.nodeid.rsplit("evals/", 1)[-1]
    if name.split("::")[0] not in MODULES:
        return
    entry = tests.setdefault(name, {"outcome": "error", "probes": None, "leaks": None})
    if report.failed:
        entry["outcome"] = "failed" if report.when == "call" else "error"
    elif report.skipped:
        entry["outcome"] = "skipped"
    elif report.when == "call":
        entry["outcome"] = "passed"
    recorded = dict(report.user_properties)
    for key in ("probes", "leaks"):
        if key in recorded:
            entry[key] = int(recorded[key])


def summarise(
    tests: Mapping[str, Mapping[str, Any]],
    started: datetime,
    finished: datetime,
    *,
    complete: bool = True,
) -> LeakReport:
    """A run that was cut short (complete=False) is never reported as passed."""
    listed = tuple(LeakTest(name=name, **entry) for name, entry in tests.items())
    leaks = sum(t.leaks or 0 for t in listed)
    return LeakReport(
        scope=SCOPE,
        started_at=started,
        finished_at=finished,
        passed=complete and leaks == 0 and all(t.outcome == "passed" for t in listed),
        failed=sum(t.outcome in ("failed", "error") for t in listed),
        probes=sum(t.probes or 0 for t in listed),
        leaks=leaks,
        tests=listed,
    )


def write(report: LeakReport, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    partial.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    partial.replace(path)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if not _started:
        _started.append(datetime.now(UTC))
    note(_tests, report)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if _tests:
        path = Path(os.environ.get("RBAC_LEAK_REPORT") or DEFAULT)
        cut_short = exitstatus in (pytest.ExitCode.INTERRUPTED, pytest.ExitCode.INTERNAL_ERROR)
        ran = {name.split("::")[0] for name in _tests}
        # A selection of the leak tests must not read as a pass of all of them.
        whole = ran == set(MODULES) and not session.config.option.keyword
        report = summarise(_tests, _started[0], datetime.now(UTC), complete=whole and not cut_short)
        write(report, path)
