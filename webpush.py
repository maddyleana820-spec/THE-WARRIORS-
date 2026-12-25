"""
Minimal Web Push sender (RFC 8030 + RFC 8291 message encryption + RFC 8292 VAPID).

Lets the installed phone app show a notification even when the app is closed.
Only needs the `cryptography` package (already installed on PythonAnywhere).
If it is missing, push is simply switched off and everything else keeps working.
"""
import base64
import json
import os
import struct
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    AVAILABLE = True
except Exception:  # pragma: no cover - depends on the server
    AVAILABLE = False


def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64u_decode(text):
    text = text.strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _hkdf(salt, ikm, info, length):
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


class Vapid:
    """The server's identity for push services. The private key is created once and kept in the data folder."""

    def __init__(self, path):
        self.path = path
        if os.path.exists(path):
            with open(path, "rb") as f:
                self.key = serialization.load_pem_private_key(f.read(), password=None)
        else:
            self.key = ec.generate_private_key(ec.SECP256R1())
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            pem = self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption())
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(pem)

    @property
    def public_key(self):
        raw = self.key.public_key().public_bytes(serialization.Encoding.X962,
                                                 serialization.PublicFormat.UncompressedPoint)
        return b64u(raw)

    def token(self, audience, subject, ttl=12 * 3600):
        header = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
        claims = b64u(json.dumps({"aud": audience, "exp": int(time.time()) + ttl, "sub": subject},
                                 separators=(",", ":")).encode())
        signing_input = ("%s.%s" % (header, claims)).encode()
        r, s = decode_dss_signature(self.key.sign(signing_input, ec.ECDSA(hashes.SHA256())))
        return "%s.%s" % (signing_input.decode(), b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big")))


def encrypt(payload, p256dh, auth):
    """Encrypt `payload` (bytes) for one browser subscription. Returns the aes128gcm request body."""
    ua_public = b64u_decode(p256dh)
    auth_secret = b64u_decode(auth)
    server_key = ec.generate_private_key(ec.SECP256R1())
    server_public = server_key.public_key().public_bytes(serialization.Encoding.X962,
                                                         serialization.PublicFormat.UncompressedPoint)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    shared = server_key.exchange(ec.ECDH(), ua_key)
    ikm = _hkdf(auth_secret, shared, b"WebPush: info\x00" + ua_public + server_public, 32)
    salt = os.urandom(16)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    ciphertext = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)   # \x02 = last (and only) record
    header = salt + struct.pack("!I", 4096) + bytes([len(server_public)]) + server_public
    return header + ciphertext


def send(subscription, data, vapid, subject, ttl=86400, urgency="normal", timeout=10):
    """POST one notification. Returns the HTTP status code (201 = accepted, 404/410 = subscription gone)."""
    endpoint = subscription["endpoint"]
    parts = urllib.parse.urlsplit(endpoint)
    if parts.scheme != "https":
        return 400
    audience = "%s://%s" % (parts.scheme, parts.netloc)
    body = encrypt(json.dumps(data).encode(), subscription["p256dh"], subscription["auth"])
    req = urllib.request.Request(endpoint, data=body, method="POST", headers={
        "Authorization": "vapid t=%s, k=%s" % (vapid.token(audience, subject), vapid.public_key),
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": str(int(ttl)),
        "Urgency": urgency,
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
