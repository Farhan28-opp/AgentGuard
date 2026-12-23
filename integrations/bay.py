"""Bay's independent Starlette checkout. Uses the public SDK only."""

import os, json, time, uuid
from pathlib import Path
from decimal import Decimal
import jwt, httpx
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from merchant_sdk import Merchant, Denied, require, verify, hash64


def build(path, tenant, client):
    merchant = Merchant(
        "bay",
        (path / "issuer.pem.pub").read_bytes(),
        client,
        (path / "token").read_text().strip(),
    )

    def catalog():
        stock = json.loads((path / "inventory.json").read_text())["stock"]
        for sku, row in stock.items():
            minor = Decimal(row.pop("unit_price")) * 100
            require(minor == int(minor), "precision")
            row.update(sku=sku, price=int(minor))
        return stock

    def cart(data, cid, start):
        require(
            set(data) <= {"agent", "sku", "coupon", "quantity"}
            and data.get("coupon") is None,
            "unsupported",
        )
        row = catalog()[data["sku"]]
        q = data["quantity"]
        require(type(q) == int and 1 <= q <= 1000, "quantity")
        end = min(start + 600, row["valid_until"])
        require(end > time.time(), "expired")
        cost = q * row["price"]
        tax = row.get("tax", 0)
        parts = [
            ("subtotal", cost),
            ("discount", 0),
            ("tax", tax),
            ("fulfillment", 0),
            ("total", cost + tax),
        ]
        line = dict(
            id="1",
            quantity=q,
            item=dict(id=row["sku"], title=row["title"], price=row["price"]),
            totals=[dict(type=k, amount=cost) for k in ("subtotal", "total")],
        )
        return dict(
            id=cid,
            jti=cid,
            iss="bay",
            aud="agentguard",
            iat=start,
            exp=end,
            tenant=tenant,
            merchant=dict(id="bay", name="Bay Market"),
            agent=data["agent"],
            offer=row["revision"],
            coupon=None,
            product=row["product"],
            status="ready_for_complete",
            currency=row["currency"],
            line_items=[line],
            totals=[dict(type=k, amount=v) for k, v in parts],
            links=[],
        )

    async def handle(request):
        try:
            if request.method == "GET":
                return JSONResponse(list(catalog().values()))
            require(
                int(request.headers.get("content-length", "100000")) <= 65536,
                "oversize",
            )
            data = await request.json()
            if request.url.path == "/quote":
                c = cart(data, uuid.uuid4().hex, int(time.time()))
                return JSONResponse(
                    dict(
                        quote=jwt.encode(
                            c, (path / "store.pem").read_bytes(), algorithm="ES256"
                        ),
                        checkout=c,
                    )
                )
            require(set(data) == {"quote", "grant"}, "invalid_checkout")
            c = verify(
                data["quote"],
                (path / "store.pem.pub").read_bytes(),
                "JWT",
                "bay",
                "agentguard",
            )
            (line,) = c["line_items"]
            current = cart(
                dict(
                    agent=c["agent"], quantity=line["quantity"], sku=line["item"]["id"]
                ),
                c["id"],
                c["iat"],
            )
            require(hash64(current) == hash64(c), "offer_changed")
            result = await run_in_threadpool(merchant.settle, data["grant"], current)
            return JSONResponse(result)
        except (Denied, ValueError, TypeError, KeyError):
            return JSONResponse({"error": "checkout_denied"}, 403)
        except httpx.HTTPError:
            return JSONResponse({"error": "guard_unavailable"}, 503)

    return Starlette(
        routes=[
            Route("/catalog", handle),
            Route("/quote", handle, methods=["POST"]),
            Route("/checkout", handle, methods=["POST"]),
        ]
    )


def factory():
    return build(
        Path(os.environ["MERCHANT_DIR"]),
        os.environ["TENANT"],
        httpx.Client(base_url=os.environ["GUARD_URL"], timeout=100),
    )
