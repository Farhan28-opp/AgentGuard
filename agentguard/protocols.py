"""AP2 autonomous profile using the pinned upstream SD-JWT implementation.
The wallet holds issuer and holder keys outside AgentGuard. Proof validation
doesn't spend authority. Submit the result through the normal reserve endpoint.
"""

import json
import time

from ap2.sdk.checkout_mandate_chain import CheckoutMandateChain
from ap2.sdk.generated.checkout_mandate import CheckoutMandate
from ap2.sdk.generated.checkout_receipt import CheckoutReceipt
from ap2.sdk.generated.open_checkout_mandate import (
    AllowedMerchants,
    LineItems,
    OpenCheckoutMandate,
)
from ap2.sdk.generated.open_payment_mandate import (
    AllowedPayees,
    AllowedPaymentInstruments,
    AmountRange,
    OpenPaymentMandate,
)
from ap2.sdk.generated.payment_mandate import PaymentMandate
from ap2.sdk.generated.payment_receipt import PaymentReceipt
from ap2.sdk.jwt_helper import create_jwt
from ap2.sdk.mandate import MandateClient
from ap2.sdk.payment_mandate_chain import PaymentMandateChain
from ap2.sdk.receipt_wrapper import ReceiptClient
from merchant_sdk import Denied, hash64, require, verify

from .models import validate


def present(policy, quote, checkout, issuer, holder, nonce, instrument):
    client = MandateClient()
    merchant = checkout["merchant"]
    line = checkout["line_items"][0]
    require(
        checkout["product"] == policy.product
        and merchant["id"] == policy.merchant
        and (not policy.sku or policy.sku == line["item"]["id"])
        and line["quantity"] <= policy.max_quantity
        and checkout["agent"] == policy.agent,
        "wrong_intent",
    )
    item = {k: line["item"][k] for k in ("id", "title")}
    cnf = {"jwk": json.loads(holder.export_public())}
    expiry = min(policy.expires, checkout["exp"])
    openc = OpenCheckoutMandate(
        cnf=cnf,
        exp=expiry,
        constraints=[
            AllowedMerchants(allowed=[merchant]),
            LineItems(
                items=[dict(id="1", acceptable_items=[item], quantity=line["quantity"])]
            ),
        ],
    )
    openp = OpenPaymentMandate(
        cnf=cnf,
        exp=expiry,
        constraints=[
            AllowedPayees(allowed=[merchant]),
            AmountRange(currency=policy.currency, max=policy.limit),
            AllowedPaymentInstruments(allowed=[instrument]),
        ],
    )
    h = hash64(quote)
    closedc = CheckoutMandate(checkout_jwt=quote, checkout_hash=h, exp=expiry)
    closedp = PaymentMandate(
        transaction_id=h,
        payee=merchant,
        payment_instrument=instrument,
        exp=expiry,
        payment_amount=dict(
            currency=checkout["currency"], amount=checkout["totals"][-1]["amount"]
        ),
    )

    def chain(root, closed, aud):
        token = client.create(payloads=[root], issuer_key=issuer)
        return client.present(
            holder_key=holder,
            mandate_token=token,
            payloads=[closed],
            aud=aud,
            nonce=nonce,
        )

    return dict(
        checkout=chain(openc, closedc, merchant["id"]),
        payment=chain(openp, closedp, "agentguard"),
    )


def verify_pair(pair, issuer_public, shop, tenant, nonce, instrument):
    try:

        def read(kind, audience):
            return MandateClient().verify(
                token=pair[kind],
                key_or_provider=lambda _: issuer_public,
                expected_aud=audience,
                expected_nonce=nonce,
                clock_skew_seconds=60,
            )

        cc = CheckoutMandateChain.parse(read("checkout", shop.id))
        pc = PaymentMandateChain.parse(read("payment", "agentguard"))
        require(cc.open_mandate.cnf == pc.open_mandate.cnf, "holder_mismatch")
        for obj in (
            cc.open_mandate,
            pc.open_mandate,
            cc.closed_mandate,
            pc.closed_mandate,
        ):
            require(obj.exp and obj.exp > time.time(), "expired_mandate")
        quote = cc.closed_mandate.checkout_jwt
        c = verify(quote, shop.public_key, "JWT", shop.id, "agentguard")
        validate(shop, c, tenant)
        require(
            not cc.verify(expected_checkout_hash=hash64(quote), checkout_jwt=quote),
            "checkout_constraints",
        )
        require(
            not pc.verify(expected_transaction_id=hash64(quote)), "payment_constraints"
        )
        payment = pc.closed_mandate
        require(
            payment.payee.model_dump(exclude_none=True) == c["merchant"]
            and payment.payment_amount.currency == c["currency"]
            and payment.payment_amount.amount == c["totals"][-1]["amount"]
            and payment.payment_instrument.model_dump(exclude_none=True) == instrument,
            "payment_mismatch",
        )
        return dict(quote=quote, checkout=c)
    except Denied:
        raise
    except Exception as ex:
        raise Denied("invalid_ap2_presentation") from ex


def reference(token):
    return hash64(token.split("~~")[-1])


def receipt(kind, token, issuer, key, **outcome):
    model = {"checkout": CheckoutReceipt, "payment": PaymentReceipt}[kind]
    body = model.model_validate(
        dict(iss=issuer, iat=int(time.time()), reference=reference(token), **outcome)
    )
    return create_jwt(
        {"alg": "ES256", "typ": "JWT"},
        body.model_dump(mode="json", exclude_none=True),
        key,
    )


def verify_receipt(kind, token, signed, public_key):
    outcome = ReceiptClient().verify_receipt(
        signed, public_key, lambda ref: ref == reference(token), kind == "payment"
    )
    require(outcome.get("verified"), "receipt_invalid")
    return outcome
