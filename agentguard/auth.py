import base64
import hashlib
import re
import secrets
import time
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from pydantic import TypeAdapter

from merchant_sdk import Denied, require

from .models import ID
from .store import one, transaction


@dataclass(frozen=True)
class Actor:
    tenant: str
    role: str
    id: str

    def want(self, role):
        require(self.role == role, "forbidden")


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def provision(actor, expires, key=None):
    for value in (actor.tenant, actor.id):
        TypeAdapter(ID).validate_python(value)
    if actor.role == "agent":
        require(
            isinstance(load_pem_public_key(key.encode()), Ed25519PublicKey),
            "invalid_agent_key",
        )
    token = secrets.token_urlsafe(32)
    with transaction() as db:
        db.execute(
            """INSERT INTO ag_credentials(digest,tenant,role,subject,expires,public_key) VALUES(%s,%s,%s,%s,%s,%s)
        ON CONFLICT(tenant,role,subject) DO UPDATE SET digest=excluded.digest,expires=excluded.expires,public_key=excluded.public_key,disabled=false""",
            (digest(token), actor.tenant, actor.role, actor.id, expires, key),
        )
    return token


def authenticate(request, body, limit):
    auth = request.headers.get("authorization", "")
    require(auth.startswith("Bearer "), "unauthenticated")
    token = digest(auth[7:])
    now = int(time.time())
    with transaction() as db:
        row = one(
            db,
            """UPDATE ag_credentials SET hits=CASE WHEN window_start=%s THEN hits+1 ELSE 1 END,
            window_start=%s WHERE digest=%s AND NOT disabled AND expires>%s RETURNING *""",
            now // 60,
            now // 60,
            token,
            now,
        )
    require(row, "unauthenticated")
    principal = Actor(row["tenant"], row["role"], row["subject"])
    request.state.actor = principal
    require(row["hits"] <= limit, "rate_limit")
    if principal.role == "agent" and request.method != "GET":
        h = request.headers
        ts, nonce = h.get("x-time", ""), h.get("x-nonce", "")
        require(
            ts.isascii()
            and ts.isdigit()
            and len(ts) <= 12
            and abs(now - int(ts)) <= 60
            and re.fullmatch("[a-zA-Z0-9_-]{20,64}", nonce),
            "stale_signature",
        )
        msg = "\n".join(
            [
                token,
                request.method,
                request.url.path,
                ts,
                nonce,
                hashlib.sha256(body).hexdigest(),
            ]
        )
        try:
            load_pem_public_key(row["public_key"].encode()).verify(
                base64.b64decode(h.get("x-signature", ""), validate=True), msg.encode()
            )
        except (InvalidSignature, ValueError) as e:
            raise Denied("bad_signature") from e
        with transaction() as db:
            db.execute("DELETE FROM ag_nonce WHERE expires<%s", (now,))
            db.execute(
                "INSERT INTO ag_nonce VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
                (token, nonce, now + 125),
            )
            require(db.rowcount == 1, "replay")
    return principal
