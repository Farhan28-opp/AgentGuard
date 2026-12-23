"""Extra local Drunix checks for v1. Run against an isolated, migrated database."""

import json, tempfile, time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from tests.test_guard_v1 import World
from app.services.drunix_client import get_client
from agentguard.authority import Ledger, assess


def run(directory):
    w = World(directory / "actors")
    w.guard.ledger = Ledger()
    w.guard.risk = assess
    mid = w.issue()
    assert w.reserve(w.quote(coupon=None), mid).json()["error"] == "price_or_currency"
    wrong = w.quote()
    wrong["checkout"]["totals"][-1]["amount"] = 1
    assert w.reserve(wrong, mid).json()["error"] == "cart_mismatch"
    quotes = [w.quote() for _ in range(4)]
    with ThreadPoolExecutor(4) as pool:
        responses = list(pool.map(lambda q: w.reserve(q, mid), quotes))
    statuses = [r.status_code for r in responses]
    assert sorted(statuses) == [200, 403, 403, 403], statuses
    assert all(
        r.is_success or r.json()["error"] == "budget_exceeded" for r in responses
    )
    winner = statuses.index(200)
    reservation = responses[winner].json()

    def check():
        return get_client().evaluate("GetReservation", [reservation["id"]])["status"]

    before = check()
    assert before == "RESERVED"
    start = time.perf_counter()
    w.api.patch(
        "/v1/mandates/" + mid, headers=w.user, json={"revoke": True}
    ).raise_for_status()
    elapsed = (time.perf_counter() - start) * 1000
    assert w.pay(reservation, quotes[winner]).status_code == 403
    after = check()
    assert after == "RELEASED"
    return dict(
        rail="simulation",
        ledger="Drunix",
        shipping_over_limit="denied",
        changed_cart="denied",
        simultaneous_requests=4,
        reserved=statuses.count(200),
        before_revocation=before,
        after_revocation=after,
        settlement_after_revoke="denied",
        revoke_and_release_ms=round(elapsed, 3),
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        print(json.dumps(run(Path(directory)), indent=2))
