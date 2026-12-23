import copy
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text

from agentguard.api import create
from agentguard.auth import Actor, provision
from agentguard.keys import Local
from agentguard.models import Policy
from agentguard.setup import bootstrap
from agentguard.shops import inventory, merchant_app
from agentguard.store import one, transaction
from alembic import command
from app.database import engine
from merchant_sdk import Denied, verify
from reference_agent import Shopper


@pytest.fixture(scope="module", autouse=True)
def schema():
    # Parent conftest creates legacy ORM tables without an Alembic stamp.
    cfg = Config("alembic.ini")
    with engine.connect() as c:
        present = c.execute(text("SELECT to_regclass('ag_mandates')")).scalar()
    if not present:
        command.stamp(cfg, "0006_hidden_at")
        command.upgrade(cfg, "head")


class World:
    def __init__(self, path):
        self.root = path
        self.tenant = uuid.uuid4().hex
        self.guard = bootstrap(path, self.tenant)
        self.guard.risk = lambda *args: None
        self.api = TestClient(create(self.guard, 10000))
        self.agent = Shopper(
            self.api, self.token("buyer"), (path / "buyer/agent.pem").read_bytes()
        )
        self.shops = {s: self.store(s) for s in ["grove", "bay"]}
        self.user = self.headers("owner")
        self.policy = dict(
            agent="buyer",
            merchant="grove",
            product="soda",
            currency="INR",
            limit=10000,
            budget=10000,
            max_quantity=1,
            expires=int(time.time()) + 1200,
        )
        self.mid = self.issue()
        self.q = self.quote()

    def token(self, name):
        return (self.root / name / "token").read_text()

    def headers(self, name):
        return {"Authorization": "Bearer " + self.token(name)}

    def store(self, name):
        path = self.root / name
        if name == "bay":
            from integrations.bay import build

            return TestClient(build(path, self.tenant, self.api))
        return TestClient(
            merchant_app(
                self.tenant,
                lambda: inventory(path),
                Local(path / "store.pem"),
                self.api,
                self.token(name),
                self.guard.key,
            )
        )

    def issue(self, **terms):
        return (
            self.api.post(
                "/v1/mandates", headers=self.user, json={**self.policy, **terms}
            )
            .raise_for_status()
            .json()["id"]
        )

    def quote(self, shop="grove", **kw):
        data = dict(
            agent="buyer",
            quantity=1,
            sku="lime" if shop == "grove" else "bottle",
            coupon="SAVE" if shop == "grove" else None,
        )
        return (
            self.shops[shop]
            .post("/quote", json={**data, **kw})
            .raise_for_status()
            .json()
        )

    def reserve(self, q=None, mid=None):
        data = dict(mandate=mid or self.mid, **(q or self.q))
        return self.api.post(
            "/v1/authorize", **self.agent.signed("/v1/authorize", data)
        )

    def pay(self, r, q=None, shop="grove"):
        return self.shops[shop].post(
            "/checkout", json=dict(grant=r["grant"], quote=(q or self.q)["quote"])
        )


@pytest.fixture
def w(tmp_path):
    return World(tmp_path / "vault")


@pytest.mark.parametrize("store", ["grove", "bay"])
def test_reference_shopper(w, store):
    r = w.agent.buy(w.shops, w.issue(merchant=store))
    assert r["state"] == "paid"
    assert (
        verify(r["receipt"], w.guard.key, "receipt+JWT", "agentguard", store)["jti"]
        == r["id"]
    )
    assert w.guard.audit.verify(w.tenant)["seq"] >= 6


def test_agent_boundary(w):
    assert w.api.get("/v1/me").status_code == 401
    assert w.api.post("/product/payments", headers=w.user).status_code == 404
    path = "/v1/mandates"
    assert w.api.post(path, **w.agent.signed(path, w.policy)).status_code == 403
    assert (
        w.api.post(path, headers=w.user, json=dict(w.policy, role="admin")).status_code
        == 422
    )
    path = "/v1/authorize"
    request = w.agent.signed(path, dict(w.q, mandate=w.mid))
    assert w.api.post(path, **request).status_code == 200
    assert w.api.post(path, **request).json()["error"] == "replay"
    request["content"] += b" "
    assert w.api.post(path, **request).json()["error"] == "bad_signature"
    other = provision(Actor("other", "user", "owner"), int(time.time()) + 60)
    assert (
        w.api.patch(
            "/v1/mandates/" + w.mid,
            headers={"Authorization": "Bearer " + other},
            json={"revoke": True},
        ).status_code
        == 403
    )
    expired = provision(Actor(w.tenant, "user", "old"), 1)
    assert (
        w.api.get("/v1/me", headers={"Authorization": "Bearer " + expired}).status_code
        == 401
    )


def test_shipping_coupon_intent(w):
    assert w.reserve(w.quote(coupon=None)).json()["error"] == "price_or_currency"
    assert w.reserve(w.quote(quantity=2)).json()["error"] == "intent_mismatch"
    assert w.reserve(w.quote("bay")).status_code == 403
    assert w.reserve(w.quote(agent="stranger")).status_code == 403
    assert w.reserve(mid=w.issue(product="bread")).status_code == 403
    assert w.reserve(mid=w.issue(currency="EUR")).status_code == 403
    assert w.reserve().status_code == 200


@pytest.mark.parametrize(
    "field",
    [
        "tax",
        "shipping",
        "quantity",
        "sku",
        "price",
        "extra",
        "coupon",
        "offer",
        "currency",
        "total",
    ],
)
def test_cart_changes(w, field):
    q = copy.deepcopy(w.q)
    c = q["checkout"]
    line = c["line_items"][0]
    if field in ("shipping", "tax", "total"):
        c["totals"][{"shipping": 3, "tax": 2, "total": 4}[field]]["amount"] += 1
    elif field == "quantity":
        line["quantity"] = 2
    elif field == "sku":
        line["item"]["id"] = "other"
    elif field == "price":
        line["item"]["price"] = 1
    elif field == "extra":
        c["line_items"].append(line)
    else:
        c[field] = "other"
    assert w.reserve(q).status_code == 403
    r = w.reserve().json()
    assert (
        w.api.post(
            "/v1/settle",
            headers=w.headers("grove"),
            json={"grant": r["grant"], "checkout": c},
        ).status_code
        == 403
    )


def test_replay_and_idempotency(w):
    r = w.reserve().json()
    assert w.reserve().json() == r
    assert w.pay(r, w.quote()).status_code == 403
    assert w.pay(r, shop="bay").status_code == 403
    assert w.pay({"grant": r["grant"][:-8] + "00000000"}).status_code == 403
    assert (
        w.api.post(
            "/v1/settle",
            **w.agent.signed(
                "/v1/settle", dict(grant=r["grant"], checkout=w.q["checkout"])
            ),
        ).status_code
        == 403
    )
    result = w.pay(r).json()
    assert result["state"] == "paid" and w.pay(r).json() == result
    assert w.reserve().status_code == 403
    with transaction() as db:
        assert (
            one(
                db,
                "SELECT count(*) n FROM ag_audit WHERE tenant=%s AND event::json->>'event'='payment_paid'",
                w.tenant,
            )["n"]
            == 1
        )


def test_race(w):
    quotes = [w.quote() for _ in range(8)]
    with ThreadPoolExecutor(8) as pool:
        responses = list(pool.map(w.reserve, quotes))
    assert sorted(r.status_code for r in responses) == [200] + [403] * 7
    assert all(
        r.json()["error"] == "budget_exceeded"
        for r in responses
        if r.status_code != 200
    )


def test_release_revoke_and_patch(w):
    r = w.reserve().json()
    for _ in range(2):
        assert w.agent.release(r["id"])["state"] == "released"
    assert w.pay(r).status_code == 403
    r = w.reserve(w.quote()).json()
    path = "/v1/mandates/" + w.mid
    assert (
        w.api.patch(path, headers=w.user, json=dict(w.policy, limit=9000)).status_code
        == 200
    )
    assert w.pay(r).status_code == 403
    assert w.reserve(w.quote()).status_code == 403
    mid = w.issue()
    q = w.quote()
    r = w.reserve(q, mid).json()
    assert (
        w.api.patch(
            "/v1/mandates/" + mid, headers=w.user, json={"revoke": True}
        ).status_code
        == 200
    )
    assert w.pay(r, q).status_code == 403
    assert w.reserve(w.quote(), mid).json()["error"] == "revoked"


def test_expiry(w, monkeypatch):
    r = w.reserve().json()
    monkeypatch.setattr("agentguard.core.now", lambda: int(time.time()) + 650)
    assert w.pay(r).status_code == 403


def test_stale_offer(w):
    r = w.reserve().json()
    file = w.root / "grove/inventory.json"
    data = json.loads(file.read_text())
    data["offers"][0]["shipping"] += 500
    file.write_text(json.dumps(data))
    assert w.pay(r).status_code == 403
    assert w.reserve(w.quote()).status_code == 403


def test_protocol(w):
    from jwcrypto.jwk import JWK

    from agentguard.protocols import present, receipt, verify_pair, verify_receipt

    issuer, holder, merchant = [
        JWK.generate(kty="EC", crv="P-256", kid=str(i)) for i in range(3)
    ]
    pub = JWK.from_json(issuer.export_public())
    shop = inventory(w.root / "grove")
    instrument = dict(id="test-wallet", type="sandbox")
    pair = present(
        Policy(**w.policy),
        **w.q,
        issuer=issuer,
        holder=holder,
        nonce="challenge",
        instrument=instrument,
    )
    assert verify_pair(pair, pub, shop, w.tenant, "challenge", instrument) == w.q
    for challenge in ("wrong", ""):
        with pytest.raises(Denied):
            verify_pair(pair, pub, shop, w.tenant, challenge, instrument)
    other = present(
        Policy(**w.policy),
        **w.quote(),
        issuer=issuer,
        holder=holder,
        nonce="challenge",
        instrument=instrument,
    )
    with pytest.raises(Denied):
        verify_pair(
            dict(pair, payment=other["payment"]),
            pub,
            shop,
            w.tenant,
            "challenge",
            instrument,
        )
    for kind, details in [
        ("checkout", dict(order_id="order")),
        (
            "payment",
            dict(
                payment_id="id",
                psp_confirmation_id="psp",
                network_confirmation_id="network",
            ),
        ),
    ]:
        signed = receipt(
            kind, pair[kind], "grove", merchant, status="Success", **details
        )
        key = JWK.from_json(merchant.export_public())
        assert verify_receipt(kind, pair[kind], signed, key)["verified"]
        with pytest.raises(Denied):
            verify_receipt(kind, other[kind], signed, key)


@pytest.mark.parametrize(
    "failure",
    ["ledger", "timeout", "paid", "cancelled", "pending", "declined", "mismatch"],
)
def test_paypal_sandbox_and_bridge(w, monkeypatch, failure):
    from agentguard.authority import Ledger
    from agentguard.payments import PayPal
    from app.config import settings
    from app.services import drunix_client
    from tests.test_drunix_integration import FakeBridge, _error

    monkeypatch.setattr(settings, "drunix_mode", "enforce")
    fake = FakeBridge()
    monkeypatch.setattr(
        drunix_client,
        "_client",
        drunix_client.DrunixClient(
            "http://bridge.test", transport=httpx.MockTransport(fake.handler)
        ),
    )
    w.guard.ledger = Ledger()
    state = {}
    captures = []

    def provider(req):
        assert req.url.host == "api-m.sandbox.paypal.com"
        if req.url.path.endswith("token"):
            return httpx.Response(200, json=dict(access_token="mock"))
        if req.url.path.endswith("/orders"):
            state.update(
                json.loads(req.content),
                id="ORDER" + w.tenant,
                status="CREATED",
                links=[
                    {
                        "rel": "approve",
                        "href": "https://www.sandbox.paypal.com/checkoutnow?token=ORDER1",
                    }
                ],
            )
            assert state["purchase_units"][0]["amount"] == dict(
                value="95.00", currency_code="USD"
            )
        elif req.url.path.endswith("/capture"):
            captures.append(req.headers["PayPal-Request-Id"])
            assert fake.functions()[-1] == "Commit"
            if failure == "declined":
                return httpx.Response(
                    422, json=dict(details=[dict(issue="INSTRUMENT_DECLINED")])
                )
            unit = state["purchase_units"][0]
            unit["payments"] = dict(
                captures=[
                    dict(
                        id="CAP" + uuid.uuid4().hex,
                        status="PENDING" if failure == "pending" else "COMPLETED",
                        amount=unit["amount"],
                    )
                ]
            )
            state["status"] = "COMPLETED"
            if failure == "timeout":
                raise httpx.ReadTimeout("lost reply")
        return httpx.Response(200, json=state)

    w.guard.provider = PayPal("client", "secret", httpx.MockTransport(provider))
    f = w.root / "grove/inventory.json"
    config = json.loads(f.read_text())
    config["offers"][0]["currency"] = "USD"
    f.write_text(json.dumps(config))
    w.guard.register(Actor(w.tenant, "admin", "ops"), inventory(f.parent))
    mid = w.issue(currency="USD")
    q = w.quote()
    r = w.reserve(q, mid).raise_for_status().json()
    first = w.pay(r, q).raise_for_status().json()
    assert first["state"] == "awaiting" and first["approval"].startswith(
        "https://www.sandbox"
    )
    assert fake.functions() == ["RegisterMandate", "RegisterRootCapability", "Reserve"]
    state["status"] = "VOIDED" if failure == "cancelled" else "APPROVED"
    if failure == "ledger":
        fake.script("Commit", _error("DRUNIX_UNAVAILABLE", status=503))
    if failure == "mismatch":
        state["purchase_units"][0]["payee"]["merchant_id"] = "another"
    second = w.pay(r, q)
    if failure in ["mismatch", "ledger"]:
        assert second.status_code == 403 and not captures
        return
    if failure == "cancelled":
        assert second.json()["state"] == "cancelled" and not captures
        return
    assert captures == ["cap-" + r["id"]]
    if failure in ["timeout", "pending"]:
        assert second.json()["state"] == (
            "unknown" if failure == "timeout" else "pending"
        )
        assert w.pay(r, q).status_code == 403
        state["purchase_units"][0]["payments"]["captures"][0]["status"] = "COMPLETED"
        second = w.api.post("/v1/reconcile/" + r["id"], headers=w.headers("ops"))
    assert second.json()["state"] == ("failed" if failure == "declined" else "paid")
    w.pay(r, q)
    assert len(captures) == 1


def test_kms(w):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from agentguard.keys import KMS

    key = w.guard.signer.key

    class Service:
        def get_public_key(self, **kwargs):
            return dict(
                KeySpec="ECC_NIST_P256",
                KeyUsage="SIGN_VERIFY",
                PublicKey=key.public_key().public_bytes(
                    serialization.Encoding.DER,
                    serialization.PublicFormat.SubjectPublicKeyInfo,
                ),
            )

        def sign(self, Message, **kw):
            return dict(Signature=key.sign(Message, ec.ECDSA(hashes.SHA256())))

    w.guard.signer = KMS("test", w.guard.key, Service())
    assert w.pay(w.reserve().json()).json()["state"] == "paid"


def test_audit_and_rate(w):
    api = TestClient(create(w.guard, limit=1))
    for _ in range(2):
        r = api.get("/v1/me", headers=w.headers("bay"))
    assert r.status_code == 429
    head = w.guard.audit.verify(w.tenant)
    with pytest.raises(Denied):
        w.guard.audit.verify(w.tenant, dict(head, seq=head["seq"] + 1))
    with pytest.raises(Denied):
        w.guard.audit.verify(w.tenant, dict(head, tag="modified"))
    import psycopg2

    with pytest.raises(psycopg2.Error):
        with transaction() as db:
            db.execute("DELETE FROM ag_audit WHERE tenant=%s", (w.tenant,))


def test_fail_closed(w, monkeypatch):
    def unavailable(*args):
        raise RuntimeError("outage")

    w.guard.risk = unavailable
    assert w.reserve().status_code == 503
    assert w.reserve(w.quote(coupon=None)).status_code == 403
    monkeypatch.setattr(engine, "raw_connection", unavailable)
    assert w.reserve().status_code == 503


def test_sweep_and_sku(w, monkeypatch):
    from agentguard.maintenance import sweep

    assert w.reserve(mid=w.issue(sku="large")).status_code == 403
    r = w.reserve().json()
    future = int(time.time()) + 650
    monkeypatch.setattr("agentguard.maintenance.now", lambda: future)
    monkeypatch.setattr("agentguard.core.now", lambda: future)
    assert not sweep(w.guard, w.tenant)
    assert w.pay(r).status_code == 403


def test_duplicate_payment_race(w):
    from agentguard.payments import Simulator

    paid = []

    class Count(Simulator):
        def perform(self, t, action):
            paid.append(t["id"])
            time.sleep(0.05)
            return super().perform(t, action)

    w.guard.provider = Count()
    r = w.reserve().json()
    with ThreadPoolExecutor(5) as pool:
        outcomes = list(pool.map(lambda _: w.pay(r), range(5)))
    assert any(res.is_success for res in outcomes)
    assert paid == [r["id"]]
    assert len({res.json()["provider_id"] for res in outcomes if res.is_success}) == 1
