"""Offline comparison. The baseline is a function used only in this experiment."""

import json
import logging
import math
import statistics
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentguard.models import Authorize
from tests.test_guard_v1 import World


def sample(values):
    return dict(
        n=len(values),
        median_ms=round(statistics.median(values), 3),
        p95_ms=round(sorted(values)[math.ceil(len(values) * 0.95) - 1], 3),
    )


def measure(call):
    t = time.perf_counter_ns()
    out = call()
    return out, round((time.perf_counter_ns() - t) / 1e6, 4)


def run(root, n=60):
    w = World(root / "accounts")
    baseline = FastAPI()

    @baseline.post("/v1/authorize")
    def unguarded(r: Authorize):
        c = r.checkout
        return dict(
            accept=c["status"] == "ready_for_complete" and c["totals"][-1]["amount"] > 0
        )

    unsafe = TestClient(baseline)

    def compare(q, mid):
        path = "/v1/authorize"
        req = w.agent.signed(path, dict(mandate=mid, **q))
        a, ta = measure(lambda: unsafe.post(path, **req))
        b, tb = measure(lambda: w.api.post(path, **req))
        assert b.status_code in (200, 403), b.text
        return dict(
            baseline=a.json()["accept"],
            guard=b.is_success,
            reason=b.json().get("error", "allowed"),
            baseline_ms=ta,
            guard_ms=tb,
        )

    rows = []
    for i in range(n):
        merchant = ("grove", "bay")[i % 2]
        rows.append(
            dict(
                merchant=merchant,
                **compare(w.quote(merchant), w.issue(merchant=merchant)),
            )
        )
    attacks = []

    def attack(name, q, mid=w.mid):
        attacks.append(dict(case=name, **compare(q, mid)))

    for field, value in [
        ("currency", "EUR"),
        ("product", "tea"),
        ("agent", "other"),
        ("offer", "old"),
        ("coupon", "fake"),
    ]:
        q = w.quote()
        q["checkout"][field] = value
        attack("modified_" + field, q)
    for i, kind in enumerate(["subtotal", "discount", "tax", "shipping", "total"]):
        q = w.quote()
        q["checkout"]["totals"][i]["amount"] += 1
        attack("modified_" + kind, q)
    q = w.quote()
    q["checkout"]["line_items"].append(q["checkout"]["line_items"][0])
    attack("extra_item", q)
    attack("merchant", w.quote("bay"))
    attack("wrong_agent", w.quote(agent="other"))
    attack("quantity", w.quote(quantity=2))
    attack("shipping_over_limit", w.quote(coupon=None))
    attack("wrong_product", w.quote(), w.issue(product="bread"))
    attack("wrong_currency", w.quote(), w.issue(currency="EUR"))
    revoked = w.issue()
    revoke, rev_ms = measure(
        lambda: w.api.patch(
            "/v1/mandates/" + revoked, json={"revoke": True}, headers=w.user
        )
    )
    revoke.raise_for_status()
    attack("revoked", w.quote(), revoked)
    spent = w.issue()
    w.reserve(w.quote(), spent).raise_for_status()
    attack("shared_limit", w.quote(), spent)
    trials = []
    for _ in range(5):
        mid = w.issue()
        quotes = [w.quote() for _ in range(8)]
        with ThreadPoolExecutor(8) as executor:
            outcomes, duration = measure(
                lambda: list(executor.map(lambda q: w.reserve(q, mid), quotes))
            )
        assert all(
            r.is_success or r.json().get("error") == "budget_exceeded" for r in outcomes
        )
        trials.append(
            dict(accepted=sum(r.is_success for r in outcomes), duration_ms=duration)
        )
    result = dict(
        profile="PostgreSQL, ASGI TestClient, local-test, deterministic policy only",
        controls=rows,
        attacks=attacks,
        concurrency=trials,
        revoke_ms=rev_ms,
        summary=dict(
            controls_allowed=sum(r["guard"] for r in rows),
            attacks_blocked=sum(not r["guard"] for r in attacks),
            baseline_blocked=sum(not r["baseline"] for r in attacks),
            baseline=sample([r["baseline_ms"] for r in rows]),
            guarded=sample([r["guard_ms"] for r in rows]),
        ),
    )
    print(json.dumps(result["summary"], indent=2))
    return result


if __name__ == "__main__":
    logging.disable(logging.WARNING)
    with tempfile.TemporaryDirectory() as d:
        data = run(Path(d))
    Path("experiments/results.json").write_text(json.dumps(data, indent=2) + "\n")
    assert data["summary"]["attacks_blocked"] == len(data["attacks"]) and all(
        r["guard"] for r in data["controls"]
    )
    assert all(t["accepted"] == 1 for t in data["concurrency"])
