"""Pure-Python Web Push (RFC 8291 aes128gcm + RFC 8292 VAPID ES256).

Uses only ``cryptography`` and ``requests`` which are already installed in this
project, so ``requirements.txt`` needs no extra dependencies.
"""

import base64
import json
import logging
import os
import struct
import time
from urllib.parse import urlparse

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    cleaned = data.strip()
    padding = "=" * (-len(cleaned) % 4)
    return base64.urlsafe_b64decode(cleaned + padding)


def is_webpush_configured() -> bool:
    return bool(
        getattr(settings, "WEBPUSH_VAPID_PUBLIC_KEY", "").strip()
        and getattr(settings, "WEBPUSH_VAPID_PRIVATE_KEY", "").strip()
    )


def generate_vapid_keypair() -> tuple[str, str]:
    """Return (public_key_b64url, private_key_b64url) for SECP256R1."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    private_bytes = private_key.private_numbers().private_value.to_bytes(32, "big")
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return _b64url_encode(public_bytes), _b64url_encode(private_bytes)


def _load_vapid_private_key(private_key_b64: str) -> ec.EllipticCurvePrivateKey:
    raw = private_key_b64.strip()
    if raw.startswith("-----BEGIN"):
        return serialization.load_pem_private_key(raw.encode("utf-8"), password=None)
    decoded = _b64url_decode(raw)
    if len(decoded) == 32:
        private_value = int.from_bytes(decoded, "big")
        return ec.derive_private_key(private_value, ec.SECP256R1())
    return serialization.load_der_private_key(decoded, password=None)


def build_vapid_headers(
    endpoint: str,
    subject: str | None = None,
    public_key_b64: str | None = None,
    private_key_b64: str | None = None,
    ttl_seconds: int = 12 * 3600,
) -> dict[str, str]:
    """Build RFC 8292 VAPID Authorization header using an ES256 JWT."""
    parsed = urlparse(endpoint)
    audience = f"{parsed.scheme}://{parsed.netloc}"
    sub = subject or getattr(settings, "WEBPUSH_VAPID_SUBJECT", "mailto:admin@localhost")
    pub = (public_key_b64 or getattr(settings, "WEBPUSH_VAPID_PUBLIC_KEY", "")).strip()
    priv = (private_key_b64 or getattr(settings, "WEBPUSH_VAPID_PRIVATE_KEY", "")).strip()

    header = _b64url_encode(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode("utf-8"))
    claims = {
        "aud": audience,
        "exp": int(time.time()) + ttl_seconds,
        "sub": sub,
    }
    payload = _b64url_encode(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{payload}".encode("ascii")

    private_key = _load_vapid_private_key(priv)
    der_sig = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    jwt_token = f"{header}.{payload}.{_b64url_encode(raw_sig)}"

    return {
        "Authorization": f"vapid t={jwt_token}, k={pub}",
    }


def encrypt_webpush_payload(payload_bytes: bytes, p256dh_b64: str, auth_b64: str) -> bytes:
    """Encrypt a Web Push message using RFC 8291 ``aes128gcm`` content encoding."""
    ua_public_bytes = _b64url_decode(p256dh_b64)
    auth_secret = _b64url_decode(auth_b64)
    ua_public_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public_bytes)

    as_private_key = ec.generate_private_key(ec.SECP256R1())
    as_public_bytes = as_private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    ecdh_secret = as_private_key.exchange(ec.ECDH(), ua_public_key)

    key_info = b"WebPush: info\x00" + ua_public_bytes + as_public_bytes
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=key_info,
    ).derive(ecdh_secret)

    salt = os.urandom(16)
    cek = HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salt,
        info=b"Content-Encoding: aes128gcm\x00",
    ).derive(ikm)
    nonce = HKDF(
        algorithm=hashes.SHA256(),
        length=12,
        salt=salt,
        info=b"Content-Encoding: nonce\x00",
    ).derive(ikm)

    # RFC 8188 final record delimiter byte (0x02)
    plaintext = payload_bytes + b"\x02"
    ciphertext = AESGCM(cek).encrypt(nonce, plaintext, None)

    record_size = 4096
    header = salt + struct.pack("!I", record_size) + bytes([len(as_public_bytes)]) + as_public_bytes
    return header + ciphertext


def send_webpush(subscription, payload_dict: dict, timeout: int = 10) -> bool:
    """Encrypt and send a push notification to a WebPushSubscription instance."""
    if not is_webpush_configured() or not subscription.is_active:
        return False
    try:
        payload_bytes = json.dumps(payload_dict).encode("utf-8")
        encrypted = encrypt_webpush_payload(payload_bytes, subscription.p256dh, subscription.auth)
        headers = {
            "TTL": "86400",
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
        }
        headers.update(build_vapid_headers(subscription.endpoint))
        response = requests.post(
            subscription.endpoint,
            data=encrypted,
            headers=headers,
            timeout=timeout,
        )
        if response.status_code in (404, 410):
            subscription.is_active = False
            subscription.save(update_fields=["is_active"])
            logger.info("Deactivated expired push subscription %s (%s)", subscription.pk, response.status_code)
            return False
        if 200 <= response.status_code < 300:
            subscription.last_used_at = timezone.now()
            subscription.save(update_fields=["last_used_at"])
            return True
        logger.warning(
            "Web push returned status %s for subscription %s: %s",
            response.status_code,
            subscription.pk,
            response.text[:200],
        )
        return False
    except Exception:
        logger.exception("Failed to send web push to subscription %s", getattr(subscription, "pk", None))
        return False
