"""Local pilot setup. Run once on a fresh local database."""

import json
import os
import secrets
import shutil
import time
from pathlib import Path

from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .auth import Actor, provision
from .authority import Ledger
from .core import Guard
from .keys import Local, generate
from .payments import Simulator
from .shops import inventory
from .store import Audit


def bootstrap(root, tenant="pilot"):
    os.umask(0o077)
    expires = int(time.time()) + 86400
    root.mkdir(exist_ok=False, parents=True)
    issuer = root / "guard"
    issuer.mkdir()
    generate(issuer / "issuer.pem")
    (issuer / "audit.key").write_bytes(secrets.token_bytes(32))
    guard = Guard(
        Local(issuer / "issuer.pem"),
        (issuer / "issuer.pem.pub").read_bytes(),
        Audit((issuer / "audit.key").read_bytes()),
        Ledger(True),
        Simulator(),
    )
    for name, role in [
        ("owner", "user"),
        ("ops", "admin"),
        ("buyer", "agent"),
        ("grove", "merchant"),
        ("bay", "merchant"),
    ]:
        path = root / name
        path.mkdir()
        pub = None
        if role == "agent":
            key = Ed25519PrivateKey.generate()
            (path / "agent.pem").write_bytes(
                key.private_bytes(
                    ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()
                )
            )
            pub = (
                key.public_key()
                .public_bytes(ser.Encoding.PEM, ser.PublicFormat.SubjectPublicKeyInfo)
                .decode()
            )
        actor = Actor(tenant, role, name)
        (path / "token").write_text(provision(actor, expires, pub))
        if role != "merchant":
            continue
        generate(path / "store.pem")
        shutil.copy(issuer / "issuer.pem.pub", path)
        info = dict(id=name, name=name.title() + " Market", payee="demo_" + name)
        common = dict(
            product="soda",
            title="Lime soda",
            currency="INR",
            revision="v1",
            valid_until=expires,
        )
        if name == "grove":
            info["offers"] = [
                dict(
                    common,
                    sku="lime",
                    price=8500,
                    shipping=2000,
                    coupon="SAVE",
                    discount=1000,
                    coupon_until=expires,
                ),
                dict(common, sku="large", price=12000),
            ]
        else:
            info["stock"] = {"bottle": dict(common, unit_price="82.50", tax=250)}
        (path / "inventory.json").write_text(json.dumps(info))
        guard.register(Actor(tenant, "admin", "ops"), inventory(path))
    return guard


if __name__ == "__main__":
    bootstrap(Path(".runtime"))
