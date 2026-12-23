"""User harness launches the independently credentialed Shopper."""

import json
import time
from pathlib import Path

import httpx

from reference_agent import Shopper


def run(url="http://127.0.0.1:9300"):
    root = Path(".runtime")
    client = httpx.Client(base_url=url, timeout=120)
    shops = {
        name: httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=120)
        for name, port in [("grove", 9301), ("bay", 9302)]
    }

    def token(name):
        return (root / name / "token").read_text().strip()

    shopper = Shopper(
        client, token("buyer"), (root / "buyer" / "agent.pem").read_bytes()
    )
    results = {}
    samples = []

    def timing(response):
        if response.request.url.path == "/v1/authorize":
            response.read()
            samples.append(round(response.elapsed.total_seconds() * 1000, 3))

    client.event_hooks["response"].append(timing)
    for name in shops:
        terms = dict(
            agent="buyer",
            merchant=name,
            product="soda",
            currency="INR",
            limit=10000,
            budget=10000,
            max_quantity=1,
            expires=int(time.time()) + 1800,
        )
        mandate = (
            client.post(
                "/v1/mandates",
                json=terms,
                headers={"Authorization": "Bearer " + token("owner")},
            )
            .raise_for_status()
            .json()
        )
        out = shopper.buy(shops, mandate["id"])
        assert out["state"] == "paid", out["state"]
        results[name] = {
            k: out[k] for k in ("id", "state", "ledger_ref", "provider_id")
        }
        results[name]["authorization_ms"] = samples[-1]
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    run()
