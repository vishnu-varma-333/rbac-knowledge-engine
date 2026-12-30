"""One JSON object per line. Fields are ids, codes and numbers: never document or query text."""

import json
import logging

log = logging.getLogger("rbac_api")

Field = str | int | float | bool | None


def event(name: str, level: int = logging.INFO, **fields: Field) -> None:
    log.log(level, json.dumps({"event": name, **fields}, separators=(",", ":")))


def configure() -> None:
    """Our events at INFO; libraries only when something is wrong."""
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    # The services' own lines also carry ids and numbers only.
    for name in (log.name, "rbac_grounding", "rbac_acl", "rbac_ingest"):
        logging.getLogger(name).setLevel(logging.INFO)
