import base64
import json
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from merchant_sdk import require


def generate(path):
    key = ec.generate_private_key(ec.SECP256R1())
    with Path(path).open("xb") as f:
        f.write(
            key.private_bytes(
                ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()
            )
        )
    Path(str(path) + ".pub").write_bytes(
        key.public_key().public_bytes(
            ser.Encoding.PEM, ser.PublicFormat.SubjectPublicKeyInfo
        )
    )


class Local:
    def __init__(self, path):
        self.key = ser.load_pem_private_key(Path(path).read_bytes(), password=None)

    def sign(self, kind, claims):
        return jwt.encode(claims, self.key, algorithm="ES256", headers={"typ": kind})


class KMS:
    """AWS asymmetric ECC_NIST_P256 key. Pin the immutable key ARN and SPKI."""

    def __init__(self, arn, public_key, client=None):
        if client is None:
            import boto3

            client = boto3.client("kms")
        self.client, self.arn = client, arn
        der = client.get_public_key(KeyId=arn)
        require(
            der["KeySpec"] == "ECC_NIST_P256"
            and der["KeyUsage"] == "SIGN_VERIFY"
            and der["PublicKey"]
            == ser.load_pem_public_key(public_key).public_bytes(
                ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo
            ),
            "key_mismatch",
        )

    def sign(self, kind, claims):
        def part(obj):
            return base64.urlsafe_b64encode(
                json.dumps(obj, separators=(",", ":")).encode()
            ).rstrip(b"=")

        body = part({"alg": "ES256", "typ": kind}) + b"." + part(claims)
        sig = self.client.sign(
            KeyId=self.arn,
            Message=body,
            MessageType="RAW",
            SigningAlgorithm="ECDSA_SHA_256",
        )["Signature"]
        raw = b"".join(n.to_bytes(32, "big") for n in decode_dss_signature(sig))
        return (body + b"." + base64.urlsafe_b64encode(raw).rstrip(b"=")).decode()
