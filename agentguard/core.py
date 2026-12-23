import json
import logging
import time
import uuid

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from merchant_sdk import Denied, check_grant, hash64, require, verify

from .authority import assess
from .models import Policy, Shop, validate
from .payments import Outcome
from .store import one, transaction


def now():
    return int(time.time())


def view(t):
    return {
        k: t[k]
        for k in (
            "id",
            "state",
            "order_id",
            "provider_id",
            "approval",
            "receipt",
            "ledger_ref",
        )
    }


def shop_for(db, tenant, mid):
    row = one(
        db,
        "SELECT config FROM ag_shops WHERE tenant=%s AND id=%s FOR SHARE",
        tenant,
        mid,
    )
    require(row, "unknown_merchant")
    return Shop.model_validate_json(row["config"])


class Guard:
    def __init__(self, signer, key, audit, ledger, provider, risk=assess):
        self.signer, self.key, self.audit, self.ledger, self.provider, self.risk = (
            signer,
            key,
            audit,
            ledger,
            provider,
            risk,
        )
        require(
            provider.name == "simulation" or ledger.mode == "enforce", "drunix_required"
        )

    def register(self, a, shop):
        a.want("admin")
        try:
            key = serialization.load_pem_public_key(shop.public_key.encode())
        except ValueError:
            raise Denied("invalid_key")
        require(
            isinstance(key, ec.EllipticCurvePublicKey)
            and isinstance(key.curve, ec.SECP256R1),
            "invalid_key",
        )
        require(len({o.sku for o in shop.offers}) == len(shop.offers), "duplicate_sku")
        with transaction() as db:
            db.execute(
                "INSERT INTO ag_shops VALUES(%s,%s,%s) ON CONFLICT(tenant,id) DO UPDATE SET config=excluded.config",
                (a.tenant, shop.id, shop.model_dump_json()),
            )
            self.audit.record(
                db,
                a,
                "merchant_registered",
                merchant=shop.id,
                config=hash64(shop.model_dump()),
            )
        return {"id": shop.id}

    def mandate(self, a, p, mid=None):
        a.want("user")
        with transaction() as db:
            require(
                p.limit <= p.budget and now() < p.expires <= now() + 31536000,
                "invalid_limits",
            )
            require(
                one(
                    db,
                    "SELECT 1 FROM ag_credentials WHERE tenant=%s AND role='agent' AND subject=%s AND NOT disabled AND expires>%s",
                    a.tenant,
                    p.agent,
                    now(),
                ),
                "unknown_agent",
            )
            if mid:
                old = self.load(db, a, mid)
                prior = Policy.model_validate_json(old["terms"])
                # Patch can tighten an existing delegation without minting new ledger authority.
                require(
                    not old["revoked"]
                    and (p.agent, p.merchant, p.product, p.currency, p.budget)
                    == (
                        prior.agent,
                        prior.merchant,
                        prior.product,
                        prior.currency,
                        prior.budget,
                    )
                    and (prior.sku is None or prior.sku == p.sku)
                    and p.limit <= prior.limit
                    and p.max_quantity <= prior.max_quantity
                    and p.expires <= prior.expires,
                    "new_mandate_required",
                )
                self.close_open(db, a, mid)
            shop_for(db, a.tenant, p.merchant)
            start = now() - 2
            ident = mid or uuid.uuid4().hex
            proof = self.signer.sign(
                "delegation+JWT",
                dict(
                    iss="agentguard",
                    aud=p.agent,
                    iat=start,
                    exp=p.expires,
                    tenant=a.tenant,
                    owner=a.id,
                    jti=ident,
                    terms=p.model_dump(),
                    mode=self.ledger.mode,
                ),
            )
            if not mid:
                self.ledger.open(ident, a, p, proof, start)
            db.execute(
                """INSERT INTO ag_mandates(id,tenant,owner,agent,terms,proof,mode) VALUES(%s,%s,%s,%s,%s,%s,%s)
              ON CONFLICT(id) DO UPDATE SET terms=excluded.terms,proof=excluded.proof""",
                (
                    ident,
                    a.tenant,
                    a.id,
                    p.agent,
                    p.model_dump_json(),
                    proof,
                    self.ledger.mode,
                ),
            )
            self.audit.record(db, a, "terms_signed", mandate=ident, proof=hash64(proof))
            return dict(id=ident, proof=proof)

    def load(self, db, a, mid):
        m = one(
            db,
            "SELECT * FROM ag_mandates WHERE tenant=%s AND id=%s FOR UPDATE",
            a.tenant,
            mid,
        )
        require(m and m["mode"] == self.ledger.mode, "unknown_mandate")
        if a.role == "user":
            require(m["owner"] == a.id, "forbidden")
        if a.role == "agent":
            require(m["agent"] == a.id, "forbidden")
        return m

    def terms(self, m):
        require(not m["revoked"], "revoked")
        p = Policy.model_validate_json(m["terms"])
        d = verify(m["proof"], self.key, "delegation+JWT", "agentguard", p.agent)
        require(
            d["jti"] == m["id"]
            and d["tenant"] == m["tenant"]
            and d["owner"] == m["owner"]
            and d["mode"] == m["mode"]
            and d["terms"] == p.model_dump()
            and p.expires > now(),
            "invalid_delegation",
        )
        return p

    def close_open(self, db, a, mid, expired=False):
        db.execute(
            """SELECT * FROM ag_tx WHERE mid=%s AND state IN ('reserved','awaiting')
           AND (%s=false OR expires<=%s) FOR UPDATE""",
            (mid, expired, now()),
        )
        for t in db.fetchall():
            self.release(db, a, t)

    def release(self, db, a, t):
        if t["state"] == "released":
            return
        require(
            t["state"] in ("reserved", "awaiting") and not t["ledger_ref"],
            "cannot_release",
        )
        self.ledger.release(t)
        db.execute(
            "UPDATE ag_tx SET state='released',approval='' WHERE id=%s", (t["id"],)
        )
        self.audit.record(db, a, "released", tx=t["id"])

    def revoke(self, a, mid):
        a.want("user")
        with transaction() as db:
            self.load(db, a, mid)
            db.execute("UPDATE ag_mandates SET revoked=true WHERE id=%s", (mid,))
            self.ledger.revoke(mid, a)
            self.close_open(db, a, mid)
            self.audit.record(db, a, "revoked", mandate=mid)
        return {"revoked": True}

    def authorize(self, a, r):
        a.want("agent")
        with transaction() as db:
            m = self.load(db, a, r.mandate)
            p = self.terms(m)
            s = shop_for(db, a.tenant, p.merchant)
            c = verify(r.quote, s.public_key, "JWT", s.id, "agentguard")
            order = validate(s, c, a.tenant)
            require(hash64(c) == hash64(r.checkout), "cart_mismatch")
            require(
                order.agent == a.id == p.agent
                and (not p.sku or p.sku == order.sku)
                and order.quantity <= p.max_quantity
                and p.product == c["product"],
                "intent_mismatch",
            )
            amount = c["totals"][-1]["amount"]
            require(
                p.currency == c["currency"] and amount <= p.limit, "price_or_currency"
            )
            if self.provider.name == "paypal-sandbox":
                require(
                    p.currency in ("USD", "EUR", "GBP"), "unsupported_paypal_currency"
                )
            self.close_open(db, a, m["id"], True)
            old = one(
                db,
                "SELECT * FROM ag_tx WHERE tenant=%s AND merchant=%s AND checkout_id=%s",
                a.tenant,
                s.id,
                c["id"],
            )
            if old:
                require(
                    old["mid"] == m["id"]
                    and old["quote"] == r.quote
                    and old["state"] == "reserved",
                    "checkout_consumed",
                )
                self.audit.record(db, a, "reservation_retry", tx=old["id"])
                return dict(id=old["id"], grant=old["grant_jwt"])
            used = int(
                one(
                    db,
                    "SELECT COALESCE(sum(amount),0) AS n FROM ag_tx WHERE mid=%s AND state!='released'",
                    m["id"],
                )["n"]
            )
            require(amount + used <= p.budget, "budget_exceeded")
            self.risk(db, a, p, amount, used, now())
            tid = uuid.uuid4().hex
            exp = min(p.expires, c["exp"], now() + 600)
            require(exp > now(), "expired")
            ref = self.ledger.reserve(m["id"], tid, a, p, amount, exp - now())
            require(exp > now(), "expired")
            grant = self.signer.sign(
                "agentguard+JWT",
                dict(
                    iss="agentguard",
                    aud=s.id,
                    iat=now(),
                    exp=exp,
                    jti=tid,
                    agent=a.id,
                    tenant=a.tenant,
                    mandate=m["id"],
                    terms_hash=hash64(m["proof"]),
                    checkout=c["id"],
                    checkout_hash=hash64(c),
                    quote_hash=hash64(r.quote),
                    currency=p.currency,
                    amount=amount,
                    payee=s.payee,
                    provider=self.provider.name,
                    ledger=ref,
                ),
            )
            db.execute(
                """INSERT INTO ag_tx(id,tenant,merchant,agent,mid,checkout_id,checkout,quote,amount,currency,payee,
              expires,grant_jwt,state,provider,updated) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'reserved',%s,%s)""",
                (
                    tid,
                    a.tenant,
                    s.id,
                    a.id,
                    m["id"],
                    c["id"],
                    json.dumps(c),
                    r.quote,
                    amount,
                    p.currency,
                    s.payee,
                    exp,
                    grant,
                    self.provider.name,
                    now(),
                ),
            )
            self.audit.record(
                db,
                a,
                "authorized",
                tx=tid,
                grant=hash64(grant),
                amount=amount,
                ledger=ref,
            )
            return dict(id=tid, grant=grant)

    def lookup(self, db, a, tid):
        row = one(db, "SELECT mid FROM ag_tx WHERE id=%s AND tenant=%s", tid, a.tenant)
        require(row, "unknown_transaction")
        m = self.load(db, a, row["mid"])
        t = one(db, "SELECT * FROM ag_tx WHERE id=%s FOR UPDATE", tid)
        if a.role == "merchant":
            require(t["merchant"] == a.id, "forbidden")
        return m, t

    def settle(self, a, r):
        a.want("merchant")
        claims = check_grant(r.grant, self.key, a.id, r.checkout)
        with transaction() as db:
            m, t = self.lookup(db, a, claims["jti"])
            require(
                t["grant_jwt"] == r.grant
                and t["provider"] == self.provider.name
                and t["amount"] == claims["amount"]
                and t["currency"] == claims["currency"]
                and t["payee"] == claims["payee"]
                and t["mid"] == claims["mandate"]
                and t["agent"] == claims["agent"]
                and t["tenant"] == claims["tenant"]
                and t["expires"] == claims["exp"],
                "wrong_binding",
            )
            if t["state"] == "paid":
                self.audit.record(db, a, "settlement_retry", tx=t["id"])
                return view(t)
            self.terms(m)
            require(
                hash64(m["proof"]) == claims["terms_hash"] and now() < t["expires"],
                "stale_grant",
            )
            s = shop_for(db, a.tenant, a.id)
            require(
                s.payee == t["payee"] and hash64(t["quote"]) == claims["quote_hash"],
                "wrong_payee_or_quote",
            )
            verify(t["quote"], s.public_key, "JWT", s.id, "agentguard")
            validate(s, r.checkout, a.tenant)
            require(t["state"] in ("reserved", "awaiting"), "not_settleable")
            if self.provider.name == "simulation":
                action = "capture"
            elif not t["order_id"]:
                action = "create"
            else:
                # An approval check cannot itself trigger a capture.
                status = self.provider.perform(t, "inspect")
                if status.state == "cancelled":
                    self.release(db, a, t)
                    return dict(id=t["id"], state="cancelled")
                require(status.state == "approved", "buyer_approval_required")
                action = "capture"
            if action == "capture":
                require(now() < t["expires"], "expired")
                t["ledger_ref"] = self.ledger.commit(t)
            db.execute(
                "UPDATE ag_tx SET state='processing',ledger_ref=%s,updated=%s WHERE id=%s",
                (t["ledger_ref"], now(), t["id"]),
            )
            self.audit.record(
                db,
                a,
                "payment_started",
                tx=t["id"],
                action=action,
                ledger=t["ledger_ref"],
            )
        return self.execute(a, t, action)

    def execute(self, a, t, action):
        try:
            outcome = self.provider.perform(t, action)
        except Exception as e:
            logging.error("Payment requires review %s %s", t["id"], type(e).__name__)
            outcome = Outcome("unknown", t["order_id"])
        with transaction() as db:
            m, current = self.lookup(db, a, t["id"])
            require(current["state"] == "processing", "state_changed")
            state = outcome.state
            if state == "approved":
                state = "awaiting"
            if t["ledger_ref"] and state == "awaiting":
                state = "unknown"
            if state == "paid":
                require(t["ledger_ref"] and outcome.provider_id, "missing_commit")
            if state == "awaiting" and (m["revoked"] or t["expires"] <= now()):
                state = "cancelled"
            if state in ("cancelled", "failed") and not t["ledger_ref"]:
                self.ledger.release(t)
                state = "released"
            receipt = ""
            if state in ("paid", "failed", "cancelled", "released"):
                receipt = self.signer.sign(
                    "receipt+JWT",
                    dict(
                        iss="agentguard",
                        aud=t["merchant"],
                        iat=now(),
                        exp=now() + 31536000,
                        jti=t["id"],
                        state=state,
                        provider=self.provider.name,
                        provider_id=outcome.provider_id,
                        grant_hash=hash64(t["grant_jwt"]),
                        order=outcome.order,
                        ledger=t["ledger_ref"],
                    ),
                )
            row = one(
                db,
                """UPDATE ag_tx SET state=%s,order_id=%s,provider_id=%s,approval=%s,receipt=%s,updated=%s
              WHERE id=%s RETURNING *""",
                state,
                outcome.order,
                outcome.provider_id,
                outcome.approval if state == "awaiting" else "",
                receipt,
                now(),
                t["id"],
            )
            self.audit.record(
                db,
                a,
                "payment_" + state,
                tx=t["id"],
                order=outcome.order,
                provider_id=outcome.provider_id,
            )
            return view(row)

    def reconcile(self, a, tid):
        a.want("admin")
        with transaction() as db:
            _, t = self.lookup(db, a, tid)
            require(
                t["provider"] == self.provider.name
                and self.provider.name == "paypal-sandbox"
                and t["order_id"]
                and (
                    t["state"] in ("unknown", "pending")
                    or t["state"] == "processing"
                    and t["updated"] < now() - 180
                ),
                "manual_review_required",
            )
            db.execute(
                "UPDATE ag_tx SET state='processing',updated=%s WHERE id=%s",
                (now(), tid),
            )
            self.audit.record(db, a, "reconcile", tx=tid)
        return self.execute(a, t, "inspect")
