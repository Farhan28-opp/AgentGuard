"""Dedicated ASGI entry point. No demo routers or unsigned payment routes."""

import json
import logging
import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.services.drunix_client import get_client
from app.services.risk_engine import get_risk_engine
from merchant_sdk import Denied, require

from .auth import Actor, authenticate
from .authority import Ledger
from .core import Guard, now, view
from .keys import KMS, Local
from .models import Authorize, Policy, Settlement, Shop, Strict
from .payments import PayPal, Simulator
from .store import Audit, one, transaction


class Revoke(Strict):
    revoke: bool


def create(guard, limit=120):
    app = FastAPI(
        title="AgentGuard v1", docs_url=None, redoc_url=None, openapi_url=None
    )

    def rejected(a, path, code):
        with transaction() as db:
            guard.audit.record(db, a, "rejected", path=path[:160], reason=code)
        logging.warning("Rejected %s %s", a.tenant, code)

    @app.middleware("http")
    async def check(request: Request, call_next):
        if request.url.path == "/health":
            return await call_next(request)
        request.state.actor = Actor("_system", "unknown", "unknown")
        try:
            size = request.headers.get("content-length", "0")
            require(
                size.isdigit()
                and int(size) <= 65536
                and "transfer-encoding" not in request.headers,
                "invalid_size",
            )
            body = await request.body()
            require(len(body) <= 65536 and not request.url.query, "invalid_request")
            await run_in_threadpool(authenticate, request, body, limit)
            response = await call_next(request)
            if response.status_code < 400:
                return response
            code, status = "invalid_request", response.status_code
        except Denied as ex:
            code = str(ex)
            status = {"rate_limit": 429, "unauthenticated": 401}.get(code, 403)
        except Exception as ex:
            logging.error("Guard failure %s", type(ex).__name__)
            code, status = "unavailable", 503
        try:
            await run_in_threadpool(
                rejected, request.state.actor, request.url.path, code
            )
        except Exception:
            logging.critical("Audit unavailable")
            return JSONResponse({"error": "unavailable"}, 503)
        return JSONResponse({"error": code}, status)

    @app.get("/health")
    def health():
        try:
            with transaction() as db:
                one(db, "SELECT 1 FROM ag_mandates LIMIT 1")
            require(get_risk_engine().is_loaded, "risk_unavailable")
            if guard.ledger.mode == "enforce":
                require(
                    get_client().health().get("chaincode_status") == "ready",
                    "ledger_down",
                )
            return dict(
                status="ok", authority=guard.ledger.mode, payment=guard.provider.name
            )
        except Exception:
            return JSONResponse({"status": "degraded"}, 503)

    @app.get("/v1/me")
    def me(request: Request):
        return request.state.actor

    @app.get("/v1/capabilities")
    def capabilities(request: Request):
        a = request.state.actor
        a.want("agent")
        with transaction() as db:
            db.execute(
                "SELECT * FROM ag_mandates WHERE tenant=%s AND agent=%s AND NOT revoked AND mode=%s",
                (a.tenant, a.id, guard.ledger.mode),
            )
            return [
                dict(id=m["id"], proof=m["proof"], terms=guard.terms(m).model_dump())
                for m in db.fetchall()
                if json.loads(m["terms"])["expires"] > now()
            ]

    @app.post("/v1/merchants")
    def register(request: Request, shop: Shop):
        return guard.register(request.state.actor, shop)

    @app.post("/v1/mandates")
    def issue(request: Request, p: Policy):
        return guard.mandate(request.state.actor, p)

    @app.patch("/v1/mandates/{mid}")
    def patch(request: Request, mid: str, p: Policy | Revoke):
        if isinstance(p, Policy):
            return guard.mandate(request.state.actor, p, mid)
        require(p.revoke, "unsupported_patch")
        return guard.revoke(request.state.actor, mid)

    @app.post("/v1/authorize")
    def reserve(request: Request, r: Authorize):
        return guard.authorize(request.state.actor, r)

    @app.post("/v1/reservations/{tid}/release")
    def release(request: Request, tid: str):
        a = request.state.actor
        a.want("agent")
        with transaction() as db:
            _, t = guard.lookup(db, a, tid)
            guard.release(db, a, t)
        return dict(id=tid, state="released")

    @app.post("/v1/settle")
    def settle(request: Request, r: Settlement):
        return guard.settle(request.state.actor, r)

    @app.get("/v1/transactions/{tid}")
    def status(request: Request, tid: str):
        with transaction() as db:
            _, t = guard.lookup(db, request.state.actor, tid)
            return view(t)

    @app.post("/v1/reconcile/{tid}")
    def reconcile(request: Request, tid: str):
        return guard.reconcile(request.state.actor, tid)

    @app.get("/v1/metrics")
    def metrics(request: Request):
        a = request.state.actor
        a.want("admin")
        with transaction() as db:
            db.execute(
                "SELECT state,count(*) AS n FROM ag_tx WHERE tenant=%s GROUP BY state",
                (a.tenant,),
            )
            counts = {r["state"]: r["n"] for r in db}
            alerts = one(
                db,
                """SELECT count(*) AS n FROM ag_tx WHERE tenant=%s AND
              (state='unknown' OR (state IN ('processing','pending') AND updated<%s))""",
                a.tenant,
                now() - 180,
            )["n"]
        return dict(
            counts=counts, alerts=alerts, checkpoint=guard.audit.verify(a.tenant)
        )

    return app


def configured_guard():
    path = Path(os.environ["GUARD_DIR"])
    local = os.getenv("GUARD_LOCAL_TEST") == "1"
    require(
        not local
        or (
            settings.app_env in ("test", "development")
            and settings.drunix_mode == "off"
        ),
        "unsafe_mode",
    )
    key = (path / "issuer.pem.pub").read_bytes()
    signer = (
        KMS(os.environ["GUARD_KMS_ARN"], key)
        if os.getenv("GUARD_KMS_ARN")
        else Local(path / "issuer.pem")
    )
    require(
        settings.app_env != "production"
        or (isinstance(signer, KMS) and settings.drunix_bridge_token),
        "insecure_config",
    )
    rail = os.environ.get("GUARD_RAIL", "simulation")
    require(rail in ("simulation", "paypal-sandbox"), "unknown_rail")
    provider = (
        Simulator()
        if rail == "simulation"
        else PayPal(os.environ["PAYPAL_CLIENT_ID"], os.environ["PAYPAL_CLIENT_SECRET"])
    )
    return Guard(
        signer, key, Audit((path / "audit.key").read_bytes()), Ledger(local), provider
    )


def factory():
    return create(configured_guard())
