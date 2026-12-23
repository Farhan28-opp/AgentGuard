from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from ap2.sdk.generated.types.checkout import Checkout
from merchant_sdk import require

ID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
Money = Annotated[int, Field(gt=0, le=10**10)]
Currency = Literal["USD", "INR", "EUR", "GBP"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Policy(Strict):
    agent: ID
    merchant: ID
    product: ID
    sku: ID | None = None
    currency: Currency
    limit: Money
    budget: Money
    max_quantity: int = Field(ge=1, le=1000)
    expires: int


class Offer(Strict):
    sku: ID
    product: ID
    title: str = Field(min_length=1, max_length=120)
    price: Money
    currency: Currency
    revision: ID
    tax: int = Field(default=0, ge=0, le=10**9)
    shipping: int = Field(default=0, ge=0, le=10**9)
    coupon: ID | None = None
    discount: int = Field(default=0, ge=0, le=10**9)
    coupon_until: int = 0
    valid_until: int


class Shop(Strict):
    id: ID
    name: str = Field(min_length=1, max_length=80)
    payee: ID
    public_key: str = Field(max_length=1024)
    offers: list[Offer] = Field(min_length=1, max_length=100)


class Request(Strict):
    sku: ID
    quantity: int = Field(ge=1, le=1000)
    agent: ID
    coupon: ID | None = None


class Authorize(Strict):
    mandate: ID
    quote: str = Field(max_length=12000)
    checkout: dict


class Settlement(Strict):
    grant: str = Field(max_length=4096)
    checkout: dict


def snapshot(shop, order, tenant, cid, iat, exp):
    offer = next((o for o in shop.offers if o.sku == order.sku), None)
    require(offer, "offer_missing")
    amount = order.quantity * offer.price
    require(exp <= offer.valid_until, "expired_offer")
    discount = 0
    if order.coupon:
        require(
            order.coupon == offer.coupon
            and exp <= offer.coupon_until
            and 0 < offer.discount < amount,
            "invalid_coupon",
        )
        discount = offer.discount
    final = amount - discount + offer.tax + offer.shipping
    summary = [
        dict(type=k, amount=v)
        for k, v in [
            ("subtotal", amount),
            ("discount", -discount),
            ("tax", offer.tax),
            ("fulfillment", offer.shipping),
            ("total", final),
        ]
    ]
    totals = [{"type": t, "amount": amount} for t in ("subtotal", "total")]
    return dict(
        id=cid,
        jti=cid,
        iss=shop.id,
        aud="agentguard",
        iat=iat,
        exp=exp,
        tenant=tenant,
        merchant=dict(id=shop.id, name=shop.name),
        agent=order.agent,
        offer=offer.revision,
        coupon=order.coupon,
        product=offer.product,
        status="ready_for_complete",
        currency=offer.currency,
        line_items=[
            dict(
                id="1",
                item=dict(id=offer.sku, title=offer.title, price=offer.price),
                quantity=order.quantity,
                totals=totals,
            )
        ],
        totals=summary,
        links=[],
    )


def validate(shop, c, tenant):
    # A strict single-SKU UCP profile. Rebuild every field from registered offer data.
    from pydantic import TypeAdapter

    from merchant_sdk import Denied, hash64

    try:
        Checkout.model_validate(c)
        line = c["line_items"][0]
        order = Request(
            sku=line["item"]["id"],
            quantity=line["quantity"],
            agent=c["agent"],
            coupon=c.get("coupon"),
        )
        cid = TypeAdapter(ID).validate_python(c["id"])
        require(
            type(c["exp"]) is type(c["iat"]) is int and 0 < c["exp"] - c["iat"] <= 900,
            "quote_lifetime",
        )
        expected = snapshot(shop, order, tenant, cid, c["iat"], c["exp"])
        require(hash64(c) == hash64(expected), "stale_or_modified_cart")
        return order
    except Denied:
        raise
    except (ValueError, TypeError, KeyError, IndexError) as e:
        raise Denied("invalid_ucp_checkout") from e
