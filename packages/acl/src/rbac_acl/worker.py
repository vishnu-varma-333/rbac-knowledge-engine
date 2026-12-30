"""`python -m rbac_acl.worker` drains the outbox; `... reconcile` compares it with OpenFGA.

Needs KB_OPENFGA_STORE_ID and KB_OPENFGA_MODEL_ID; KB_DSN, KB_OPENFGA_URL and
KB_OPENFGA_TOKEN default to the local services.
"""

import argparse
import asyncio
import logging
import os
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

import httpx
from rbac_authz import OpenFGA

from rbac_acl.service import AclService
from rbac_acl.store import PostgresOutbox

DEFAULT_DSN = "postgresql://kb:kb_local@127.0.0.1:15432/kb"

log = logging.getLogger("rbac_acl")


async def run(service: AclService, stop: asyncio.Event, poll_s: float = 0.2) -> None:
    """Drain until stopped. An unreachable database is retried with growing pauses."""
    failures = 0
    while not stop.is_set():
        try:
            applied = await service.drain_once()
            failures = 0
        except Exception as error:
            failures += 1
            applied = 0
            log.error("drain failed: %s", type(error).__name__)
        if not applied:
            pause = min(poll_s * 2.0 ** min(failures, 10), 10.0)
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), pause)


@asynccontextmanager
async def service_from_env(prefix: str) -> AsyncIterator[AclService]:
    store_id, model_id = (
        os.environ.get("KB_OPENFGA_STORE_ID"),
        os.environ.get("KB_OPENFGA_MODEL_ID"),
    )
    if not store_id or not model_id:
        raise SystemExit("set KB_OPENFGA_STORE_ID and KB_OPENFGA_MODEL_ID")
    token = os.environ.get("KB_OPENFGA_TOKEN", "local-dev-key")
    async with httpx.AsyncClient(
        base_url=os.environ.get("KB_OPENFGA_URL", "http://127.0.0.1:18080"),
        headers={"Authorization": f"Bearer {token}"},
        timeout=5,
    ) as http:
        store = PostgresOutbox(os.environ.get("KB_DSN", DEFAULT_DSN), prefix)
        service = AclService(store, OpenFGA(http, store_id, model_id))
        await service.setup()
        yield service


async def _main(args: argparse.Namespace) -> int:
    async with service_from_env(args.prefix) as service:
        if args.command == "reconcile":
            report = await service.reconcile(repair=args.repair)
            print(f"tuples checked: {report.checked}")
            print(f"still pending: {report.pending}")
            print(f"drift: {len(report.drift)}")
            for d in report.drift:
                wanted = "present" if d.should_exist else "absent"
                fixed = " (repaired)" if d.repaired else ""
                key = d.tuple_key
                print(f"  seq {d.seq}: {key.user} {key.relation} {key.object} "
                      f"should be {wanted}{fixed}")  # fmt: skip
            return 1 if any(not d.repaired for d in report.drift) else 0
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signum, stop.set)
        await run(service, stop, args.poll)
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="rbac_acl.worker")
    parser.add_argument("command", nargs="?", choices=("drain", "reconcile"), default="drain")
    parser.add_argument(
        "--prefix",
        default=os.environ.get("KB_ACL_PREFIX") or "acl",
        help="table name prefix (KB_ACL_PREFIX), the same as the API's",
    )
    parser.add_argument("--poll", type=float, default=0.2, help="seconds between empty passes")
    parser.add_argument(
        "--repair", action="store_true", help="with reconcile: remove access that should be gone"
    )
    args = parser.parse_args()
    if args.poll <= 0:
        parser.error("--poll must be positive")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
