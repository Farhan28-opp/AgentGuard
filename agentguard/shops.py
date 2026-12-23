"""Two merchant backends with different inventory formats and isolated keys."""

import json
import logging
import os
import time
import uuid
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from merchant_sdk import Denied, Merchant, require, verify

from .keys import Local
from .models import Request, Shop, Strict, snapshot, validate


class Pay(Strict):
    grant: str
    quote: str


def merchant_app(tenant, load, signer, client, token, public):
    store = load()
    app = FastAPI(title=store.name)
    guard = Merchant(store.id, public, client, token)

    @app.middleware("http")
    async def audit(request, call_next):
        try:
            response = await call_next(request)
        except Exception:
            logging.exception("merchant failure %s", store.id)
            return JSONResponse({"error": "unavailable"}, 503)
        if request.method == "POST":
            logging.getLogger("uvicorn.error").info(
                "merchant=%s path=%s status=%s",
                store.id,
                request.url.path[:120],
                response.status_code,
            )
        return response

    @app.exception_handler(Denied)
    async def denied(_, exc):
        return JSONResponse({"error": str(exc)}, 403)

    @app.get("/catalog")
    def catalog():
        return [o.model_dump() for o in load().offers if o.valid_until > time.time()]

    @app.post("/quote")
    def quote(order: Request):
        now = int(time.time())
        shop = load()
        offer = next((o for o in shop.offers if o.sku == order.sku), None)
        require(offer, "unknown_offer")
        end = min(
            now + 600,
            offer.valid_until,
            offer.coupon_until if order.coupon else offer.valid_until,
        )
        require(end > now, "expired_offer")
        c = snapshot(shop, order, tenant, uuid.uuid4().hex, now, end)
        return dict(quote=signer.sign("JWT", c), checkout=c)

    @app.post("/checkout")
    def checkout(pay: Pay):
        shop = load()
        c = verify(pay.quote, shop.public_key, "JWT", store.id, "agentguard")
        validate(shop, c, tenant)
        return guard.settle(pay.grant, c)

    return app


def inventory(path):
    config = json.loads((path / "inventory.json").read_text())
    if "stock" in config:
        # The second merchant exports a keyed stock map with prices in decimal major units.
        from decimal import Decimal

        def offer(sku, row):
            price = Decimal(row.pop("unit_price")) * 100
            require(price == int(price), "fractional_minor_unit")
            return dict(sku=sku, price=int(price), **row)

        config["offers"] = [offer(sku, row) for sku, row in config.pop("stock").items()]
    return Shop(**config, public_key=(path / "store.pem.pub").read_text())


def factory():
    path = Path(os.environ["MERCHANT_DIR"])
    return merchant_app(
        os.environ["TENANT"],
        lambda: inventory(path),
        Local(path / "store.pem"),
        httpx.Client(base_url=os.environ["GUARD_URL"], timeout=100),
        (path / "token").read_text().strip(),
        (path / "issuer.pem.pub").read_bytes(),
    )
