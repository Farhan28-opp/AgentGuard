"""Public-key-only AgentGuard verifier and merchant settlement client."""

import base64
import hashlib

import jwt
import rfc8785


class Denied(ValueError):
    pass


def require(ok, code):
    if not ok:
        raise Denied(code)


def hash64(value):
    raw = value.encode() if isinstance(value, str) else rfc8785.dumps(value)
    return base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode()


def verify(token, key, kind, issuer, audience, *, historical=False):
    try:
        header = jwt.get_unverified_header(token)
        require(header.get("typ") == kind and not header.get("crit"), "wrong_type")
        return jwt.decode(
            token,
            key,
            algorithms=["ES256"],
            audience=audience,
            issuer=issuer,
            options={
                "require": ["exp", "iat", "jti", "iss", "aud"],
                "verify_exp": not historical,
                "strict_aud": True,
            },
        )
    except jwt.PyJWTError as e:
        raise Denied("invalid_or_expired_signature") from e


def check_grant(grant, key, merchant, checkout, *, historical=False):
    claims = verify(
        grant, key, "agentguard+JWT", "agentguard", merchant, historical=historical
    )
    require(
        claims["checkout_hash"] == hash64(checkout)
        and claims["checkout"] == checkout["id"]
        and checkout["merchant"]["id"] == merchant
        and claims["amount"] == checkout["totals"][-1]["amount"]
        and claims["currency"] == checkout["currency"]
        and claims["agent"] == checkout["agent"]
        and claims["tenant"] == checkout["tenant"],
        "checkout_changed",
    )
    return claims


class Merchant:
    """The host must obtain checkout from its own final, locked merchant snapshot."""

    def __init__(self, merchant, key, client, secret):
        self.merchant, self.key, self.client, self.secret = (
            merchant,
            key,
            client,
            secret,
        )

    def settle(self, grant, checkout):
        claims = check_grant(grant, self.key, self.merchant, checkout)
        response = self.client.post(
            "/v1/settle",
            json={"grant": grant, "checkout": checkout},
            headers={"Authorization": "Bearer " + self.secret},
        )
        if response.status_code != 200:
            raise Denied("settlement_rejected")
        result = response.json()
        if result["state"] == "paid":
            receipt = verify(
                result["receipt"],
                self.key,
                "receipt+JWT",
                "agentguard",
                self.merchant,
                historical=True,
            )
            require(
                receipt["jti"] == claims["jti"]
                and receipt["grant_hash"] == hash64(grant)
                and receipt["state"] == "paid"
                and receipt["provider_id"] == result["provider_id"],
                "bad_receipt",
            )
        return result
