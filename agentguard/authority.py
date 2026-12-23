"""v1 maps each signed mandate to one Drunix root capability. Never fall back on bridge errors."""

import hashlib
import json

from app.services import ledger_sync
from app.services.risk_engine import get_risk_engine
from merchant_sdk import require

from .store import one


class Ledger:
    def __init__(self, local=False):
        require(local or ledger_sync.enabled(), "drunix_required")
        self.mode = "local-test" if local else "enforce"

    def call(self, fn, kind, ref, args):
        if self.mode == "local-test":
            return "local-test"
        require(ledger_sync.enabled(), "drunix_required")
        return ledger_sync._submit(fn, kind, ref, args, source="guard_v1").tx_id

    def open(self, mid, a, p, proof, start):
        owner = a.tenant + "/" + a.id
        self.call(
            "RegisterMandate",
            "mandate",
            mid,
            [mid, owner, owner, p.currency, p.budget, start, p.expires],
        )
        self.call(
            "RegisterRootCapability",
            "capability",
            mid,
            [
                "cap-" + mid,
                mid,
                a.tenant + "/" + p.agent,
                p.budget,
                p.product,
                json.dumps([p.merchant]),
                "[]",
                start,
                p.expires,
                hashlib.sha256(proof.encode()).hexdigest(),
            ],
        )

    def revoke(self, mid, a):
        if self.mode == "enforce":
            ledger_sync._submit_restrictive(
                "RevokeMandate", "mandate", mid, [mid, a.tenant + "/" + a.id]
            )

    def reserve(self, mid, tid, a, p, amount, ttl):
        return self.call(
            "Reserve",
            "reservation",
            tid,
            [
                "cap-" + mid,
                tid,
                a.tenant + "/" + a.id,
                amount,
                p.currency,
                p.merchant,
                p.product,
                tid,
                ttl,
            ],
        )

    def commit(self, t):
        return self.call(
            "Commit",
            "reservation",
            t["id"],
            [t["id"], t["tenant"] + "/" + t["agent"], "guard-" + t["id"]],
        )

    def release(self, t):
        if self.mode == "enforce":
            ledger_sync._submit_restrictive(
                "Release", "reservation", t["id"], [t["id"], t["agent"], "closed"]
            )


def assess(db, a, p, amount, used, now):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.config import settings

    risk = get_risk_engine()
    require(risk.is_loaded, "risk_unavailable")
    stats = one(
        db,
        """SELECT count(*) AS n,avg(amount) AS mean,stddev_pop(amount) AS sd,
      count(*) FILTER(WHERE merchant=%s) AS known FROM ag_tx
      WHERE tenant=%s AND agent=%s AND currency=%s AND updated>=%s""",
        p.merchant,
        a.tenant,
        a.id,
        p.currency,
        now - 3600,
    )
    hour = datetime.fromtimestamp(now, ZoneInfo(settings.risk_timezone)).hour
    result = risk.evaluate(
        dict(
            transaction_velocity_1h=stats["n"],
            amount_z_score=float((amount - stats["mean"]) / stats["sd"])
            if stats["sd"]
            else 0,
            new_merchant_ratio=float(not stats["known"]),
            authority_consumption_rate=(used + amount) / p.budget,
            delegation_rate=0,
            time_deviation=float(
                not settings.risk_normal_hours_start
                <= hour
                < settings.risk_normal_hours_end
            ),
        )
    )
    require(result.action.value == "ALLOW", "risk_" + result.action.value)
