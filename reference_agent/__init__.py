"""Agent process. Requires only httpx and cryptography."""

import base64
import hashlib
import json
import secrets
import time

from cryptography.hazmat.primitives.serialization import load_pem_private_key


class Shopper:
    def __init__(self, client, token, pem):
        self.client, self.token = client, token
        self.key = load_pem_private_key(pem, password=None)
        self.auth = {"Authorization": "Bearer " + token}

    def signed(self, path, data):
        body = json.dumps(data, separators=(",", ":")).encode()
        ts, nonce = str(int(time.time())), secrets.token_hex(16)
        msg = "\n".join(
            [
                hashlib.sha256(self.token.encode()).hexdigest(),
                "POST",
                path,
                ts,
                nonce,
                hashlib.sha256(body).hexdigest(),
            ]
        )
        return dict(
            content=body,
            headers={
                **self.auth,
                "Content-Type": "application/json",
                "X-Time": ts,
                "X-Nonce": nonce,
                "X-Signature": base64.b64encode(self.key.sign(msg.encode())).decode(),
            },
        )

    def post(self, path, data):
        return (
            self.client.post(path, **self.signed(path, data)).raise_for_status().json()
        )

    def reserve(self, mid, quote):
        return self.post("/v1/authorize", dict(mandate=mid, **quote))

    def release(self, tid):
        return self.post("/v1/reservations/" + tid + "/release", {})

    def buy(self, shops, mid):
        def get(path):
            return (
                self.client.get("/v1/" + path, headers=self.auth)
                .raise_for_status()
                .json()
            )

        agent = get("me")["id"]
        terms = next(m["terms"] for m in get("capabilities") if m["id"] == mid)
        shop = shops[terms["merchant"]]
        quotes = []
        for o in shop.get("/catalog").raise_for_status().json():
            if terms.get("sku") and terms["sku"] != o["sku"]:
                continue
            if o["product"] != terms["product"] or o["currency"] != terms["currency"]:
                continue
            response = shop.post(
                "/quote",
                json=dict(
                    agent=agent, sku=o["sku"], quantity=1, coupon=o.get("coupon")
                ),
            )
            if response.is_success:
                quotes.append(response.json())
        quote = min(quotes, key=lambda q: q["checkout"]["totals"][-1]["amount"])
        auth = self.reserve(mid, quote)
        return (
            shop.post(
                "/checkout", json={"quote": quote["quote"], "grant": auth["grant"]}
            )
            .raise_for_status()
            .json()
        )
