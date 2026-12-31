"""The summary of the last leak-test run: written by the eval suite, shown by GET /audit.

It describes a test run over the sample corpus with fake models, not the running server or its
data, and holds test names and numbers only. No file, or one that does not parse, is reported
as absent; nothing is filled in.
"""

import logging
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from rbac_api import logs

DEFAULT_PATH = "evals/out/leak-report.json"
MAX_BYTES = 256 * 1024


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class LeakTest(_Model):
    name: str
    outcome: str
    """passed, failed, error or skipped."""
    probes: int | None = None
    """None: the test does not count them, or stopped before it did."""
    leaks: int | None = None


class LeakReport(_Model):
    scope: str
    started_at: datetime
    finished_at: datetime
    passed: bool
    """The run was not cut short, every test listed passed and none counted a leak. Says nothing
    about tests not listed."""
    failed: int = Field(ge=0)
    probes: int = Field(ge=0)
    leaks: int = Field(ge=0)
    tests: tuple[LeakTest, ...]


def load(path: str) -> LeakReport | None:
    try:
        with Path(path).open("rb") as file:
            data = file.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("too large")
        return LeakReport.model_validate_json(data)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, ValidationError) as error:
        logs.event("leak_report_unreadable", logging.WARNING, error_type=type(error).__name__)
        return None
