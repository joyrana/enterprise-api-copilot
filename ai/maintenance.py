"""Scheduled maintenance of the agent's durable state.

    python -m ai.maintenance purge --days 90 [--dry-run]

Run it daily (the Helm chart ships a CronJob). Runs waiting for a person and writes with an
unknown outcome are never deleted, whatever their age.
"""

from __future__ import annotations

import argparse
import json
import os

from ai.storage.sql_store import SqlRuntimeStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ai.maintenance")
    parser.add_argument("task", choices=["purge"])
    parser.add_argument(
        "--days", type=float, default=float(os.environ.get("COPILOT_RETENTION_DAYS") or 90)
    )
    parser.add_argument("--dry-run", action="store_true", help="count, delete nothing")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be at least 1")
    target = os.environ.get("COPILOT_STATE_DB")
    if not target:
        parser.error("COPILOT_STATE_DB is not set")
    store = SqlRuntimeStore.open(target)
    try:
        counts = store.purge(args.days * 86_400, dry_run=args.dry_run)
    finally:
        store.close()
    print(json.dumps({"dry_run": args.dry_run, "days": args.days, "deleted": counts}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
