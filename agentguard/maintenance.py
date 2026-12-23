"""One bounded maintenance cycle. Schedule externally, once per tenant."""

import argparse
import json
import sys
from pathlib import Path

from app.services import ledger_sync
from merchant_sdk import Denied

from .auth import Actor
from .core import now
from .store import transaction


def sweep(guard, tenant):
    actor = Actor(tenant, "admin", "maintenance")
    with transaction() as db:
        db.execute(
            """SELECT DISTINCT mid FROM ag_tx WHERE tenant=%s AND state IN ('reserved','awaiting')
           AND expires<=%s ORDER BY mid LIMIT 100""",
            (tenant, now()),
        )
        mids = [r["mid"] for r in db]
    for mid in mids:
        with transaction() as db:
            guard.load(db, actor, mid)
            guard.close_open(db, actor, mid, True)
    if ledger_sync.enabled():
        ledger_sync.retry_pending()
    with transaction() as db:
        db.execute(
            """SELECT id FROM ag_tx WHERE tenant=%s AND (state IN ('unknown','pending')
           OR (state='processing' AND updated<%s)) ORDER BY updated LIMIT 100""",
            (tenant, now() - 180),
        )
        pending = [r["id"] for r in db]
    alerts = []
    for tid in pending:
        try:
            if guard.reconcile(actor, tid)["state"] != "paid":
                alerts.append(tid)
        except Denied:
            alerts.append(tid)
    return alerts


def main():
    from .api import configured_guard

    parser = argparse.ArgumentParser()
    parser.add_argument("tenant")
    parser.add_argument(
        "--previous", type=Path, help="Trusted checkpoint JSON from an external store"
    )
    args = parser.parse_args()
    guard = configured_guard()
    prior = json.loads(args.previous.read_text()) if args.previous else None
    guard.audit.verify(args.tenant, prior)
    alerts = sweep(guard, args.tenant)
    print(json.dumps(guard.audit.verify(args.tenant, prior)))
    if alerts:
        print(json.dumps({"review": alerts}), file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
