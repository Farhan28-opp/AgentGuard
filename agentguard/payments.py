"""No production PayPal host. Only a validated provider response can release a hold."""

from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import urlparse

import httpx

from merchant_sdk import require


@dataclass(frozen=True)
class Outcome:
    state: str
    order: str = ""
    provider_id: str = ""
    approval: str = ""


class Simulator:
    name = "simulation"

    def perform(self, tx, action):
        return Outcome("paid", "sim-" + tx["id"], "capture-" + tx["id"])


class PayPal:
    name = "paypal-sandbox"
    HOST = "https://api-m.sandbox.paypal.com"

    def __init__(self, client_id, secret, transport=None):
        require(client_id and secret, "missing_paypal_credentials")
        self.credentials = (client_id, secret)
        self.http = httpx.Client(
            base_url=self.HOST, timeout=10, transport=transport, follow_redirects=False
        )

    def perform(self, tx, action):
        require(tx["currency"] in ("USD", "EUR", "GBP"), "unsupported_paypal_currency")
        token = self.http.post(
            "/v1/oauth2/token",
            auth=self.credentials,
            data={"grant_type": "client_credentials"},
        )
        token.raise_for_status()
        headers = {
            "Authorization": "Bearer " + token.json()["access_token"],
            "Prefer": "return=representation",
        }
        path = "/v2/checkout/orders"
        tid = tx["id"]
        amount = {
            "value": format(Decimal(tx["amount"]) / 100, ".2f"),
            "currency_code": tx["currency"],
        }
        unit = {
            "reference_id": tid,
            "custom_id": tid,
            "amount": amount,
            "payee": {"merchant_id": tx["payee"]},
        }
        if action == "create":
            headers["PayPal-Request-Id"] = "new-" + tid
            r = self.http.post(
                path,
                headers=headers,
                json={
                    "intent": "CAPTURE",
                    "purchase_units": [unit],
                    "application_context": {"shipping_preference": "NO_SHIPPING"},
                },
            )
        else:
            require(tx["order_id"] and tx["order_id"].isalnum(), "bad_order_id")
            path += "/" + tx["order_id"]
            r = self.http.get(path, headers=headers)
        r.raise_for_status()
        data = r.json()

        def check(d, oid):
            require(
                d["id"] == oid and oid.isalnum() and d["intent"] == "CAPTURE",
                "wrong_order",
            )
            (actual,) = d["purchase_units"]
            for key in ("reference_id", "custom_id"):
                require(actual[key] == tid, "wrong_transaction")
            require(
                actual["payee"]["merchant_id"] == tx["payee"]
                and actual["amount"] == amount,
                "wrong_payee_or_amount",
            )
            return actual

        oid = tx["order_id"] or data["id"]
        actual = check(data, oid)
        if data["status"] == "APPROVED" and action == "capture":
            headers["PayPal-Request-Id"] = "cap-" + tid
            r = self.http.post(path + "/capture", headers=headers, json={})
            if r.status_code == 422 and any(
                d.get("issue") == "INSTRUMENT_DECLINED"
                for d in r.json().get("details", [])
            ):
                return Outcome("failed", oid)
            r.raise_for_status()
            data = r.json()
            actual = check(data, oid)
        captures = actual.get("payments", {}).get("captures", [])
        if captures:
            (capture,) = captures
            require(capture["amount"] == amount and capture["id"], "capture_mismatch")
            if capture["status"] == "COMPLETED" and data["status"] == "COMPLETED":
                return Outcome("paid", oid, capture["id"])
            if capture["status"] in ("DECLINED", "FAILED", "DENIED"):
                return Outcome("failed", oid)
            return Outcome("pending", oid)
        if data["status"] == "VOIDED":
            return Outcome("cancelled", oid)
        if data["status"] == "APPROVED":
            return Outcome("approved", oid)
        if data["status"] in ("CREATED", "SAVED", "PAYER_ACTION_REQUIRED", "APPROVED"):
            url = next(
                (
                    x["href"]
                    for x in data.get("links", [])
                    if x["rel"] in ("approve", "payer-action")
                ),
                "",
            )
            if url:
                u = urlparse(url)
                require(
                    u.scheme == "https"
                    and u.netloc in ("www.sandbox.paypal.com", "sandbox.paypal.com"),
                    "unsafe_redirect",
                )
            return Outcome("awaiting", oid, approval=url)
        return Outcome("pending", oid)
