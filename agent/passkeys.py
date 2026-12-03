"""Passkeys (WebAuthn) for signing in to the website, checked on the server.

Only what Hester needs: no attestation (we don't care which device made the
key, only that the same key signs later), user verification required
(fingerprint, face or PIN), and the site's own address as the origin. Browsers
allow passkeys only on HTTPS, so they work when the site was opened with
`./hester open cloudflare` or `./hester open https`.

Signatures are checked with the `cryptography` package. The rest (CBOR, the
authenticator data) is parsed here, strictly, with sizes limited.
"""

from __future__ import annotations

import base64
import hashlib
import json
import struct
from dataclasses import dataclass

ALGS = (-7, -8, -257)  # ES256, EdDSA, RS256: what browsers and password managers make
UP, UV, AT = 0x01, 0x04, 0x40


class PasskeyError(ValueError):
    pass


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64u(text: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except Exception:
        raise PasskeyError("bad base64") from None


# ------------------------------------------------------------------ CBOR (the subset WebAuthn uses)


def cbor_decode(data: bytes, pos: int = 0, depth: int = 0):
    """(value, next position). Integers, byte and text strings, arrays, maps, simple values."""
    if depth > 8:
        raise PasskeyError("CBOR too deep")
    if pos >= len(data):
        raise PasskeyError("CBOR cut short")
    major, info = data[pos] >> 5, data[pos] & 31
    pos += 1
    if info < 24:
        n = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        if pos + size > len(data):
            raise PasskeyError("CBOR cut short")
        n = int.from_bytes(data[pos:pos + size], "big")
        pos += size
    else:
        raise PasskeyError("CBOR: indefinite lengths aren't used here")
    if major == 0:
        return n, pos
    if major == 1:
        return -1 - n, pos
    if major in (2, 3):
        if pos + n > len(data):
            raise PasskeyError("CBOR cut short")
        raw = data[pos:pos + n]
        return (raw if major == 2 else raw.decode("utf-8")), pos + n
    if major == 4:
        if n > 64:
            raise PasskeyError("CBOR array too long")
        out = []
        for _ in range(n):
            v, pos = cbor_decode(data, pos, depth + 1)
            out.append(v)
        return out, pos
    if major == 5:
        if n > 64:
            raise PasskeyError("CBOR map too long")
        m = {}
        for _ in range(n):
            k, pos = cbor_decode(data, pos, depth + 1)
            v, pos = cbor_decode(data, pos, depth + 1)
            if isinstance(k, (list, dict)):
                raise PasskeyError("CBOR: odd map key")
            m[k] = v
        return m, pos
    if major == 7 and info in (20, 21, 22):
        return {20: False, 21: True, 22: None}[info], pos
    raise PasskeyError("CBOR: type not used here")


# ------------------------------------------------------------------ keys


def _public_key(cose: dict):
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
    alg, kty = cose.get(3), cose.get(1)
    try:
        if alg == -7 and kty == 2 and cose.get(-1) == 1:
            x, y = cose[-2], cose[-3]
            if len(x) != 32 or len(y) != 32:
                raise PasskeyError("bad P-256 key")
            return alg, ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"),
                                                      ec.SECP256R1()).public_key()
        if alg == -8 and kty == 1 and cose.get(-1) == 6:
            return alg, ed25519.Ed25519PublicKey.from_public_bytes(cose[-2])
        if alg == -257 and kty == 3:
            n, e = int.from_bytes(cose[-1], "big"), int.from_bytes(cose[-2], "big")
            if n.bit_length() < 2048:
                raise PasskeyError("RSA key too short")
            return alg, rsa.RSAPublicNumbers(e, n).public_key()
    except PasskeyError:
        raise
    except Exception:
        raise PasskeyError("bad key") from None
    raise PasskeyError("this kind of key isn't supported")


def _verify(cose_bytes: bytes, signature: bytes, data: bytes) -> None:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding
    alg, key = _public_key(cbor_decode(cose_bytes)[0])
    try:
        if alg == -7:
            key.verify(signature, data, ec.ECDSA(hashes.SHA256()))
        elif alg == -8:
            key.verify(signature, data)
        else:
            key.verify(signature, data, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        raise PasskeyError("the signature doesn't match") from None


# ------------------------------------------------------------------ the two ceremonies


@dataclass
class NewKey:
    id: str          # base64url credential id
    cose: bytes      # its public key, as the authenticator gave it
    sign_count: int


def _client_data(raw: bytes, kind: str, origin: str) -> str:
    try:
        cd = json.loads(raw)
    except Exception:
        raise PasskeyError("bad client data") from None
    if not isinstance(cd, dict) or cd.get("type") != kind:
        raise PasskeyError("wrong kind of request")
    if cd.get("origin") != origin:
        raise PasskeyError("made for another site")
    if cd.get("crossOrigin"):
        raise PasskeyError("made inside another site")
    ch = cd.get("challenge")
    if not isinstance(ch, str):
        raise PasskeyError("no challenge")
    return ch


def _auth_data(ad: bytes, rp_id: str) -> tuple[int, int]:
    if len(ad) < 37:
        raise PasskeyError("authenticator data cut short")
    if ad[:32] != hashlib.sha256(rp_id.encode()).digest():
        raise PasskeyError("made for another site")
    flags = ad[32]
    if not flags & UP or not flags & UV:
        raise PasskeyError("the device didn't check it's you (fingerprint, face or PIN)")
    return flags, struct.unpack(">I", ad[33:37])[0]


def challenge_of(client_data_json: bytes) -> str:
    """The challenge the browser signed, so the caller can look it up (and spend it) first."""
    try:
        ch = json.loads(client_data_json).get("challenge")
    except Exception:
        raise PasskeyError("bad client data") from None
    if not isinstance(ch, str):
        raise PasskeyError("no challenge")
    return ch


def check_registration(*, raw_id: str, client_data_json: bytes, attestation_object: bytes,
                       rp_id: str, origin: str) -> NewKey:
    _client_data(client_data_json, "webauthn.create", origin)
    att, _ = cbor_decode(attestation_object)
    ad = att.get("authData") if isinstance(att, dict) else None
    if not isinstance(ad, bytes):
        raise PasskeyError("no authenticator data")
    flags, count = _auth_data(ad, rp_id)
    if not flags & AT or len(ad) < 55:
        raise PasskeyError("no key in the answer")
    n = struct.unpack(">H", ad[53:55])[0]
    if n > 1023 or len(ad) < 55 + n:
        raise PasskeyError("bad credential id")
    cred_id = ad[55:55 + n]
    if b64u(cred_id) != raw_id:
        raise PasskeyError("the key id doesn't match")
    cose_obj, end = cbor_decode(ad, 55 + n)
    cose = ad[55 + n:end]
    _public_key(cose_obj)  # a kind we can check later
    return NewKey(raw_id, cose, count)


def check_assertion(*, cose: bytes, stored_count: int, client_data_json: bytes, authenticator_data: bytes,
                    signature: bytes, rp_id: str, origin: str) -> int:
    """The new signature counter if the passkey signed this sign-in; PasskeyError otherwise."""
    _client_data(client_data_json, "webauthn.get", origin)
    _, count = _auth_data(authenticator_data, rp_id)
    _verify(cose, signature, authenticator_data + hashlib.sha256(client_data_json).digest())
    if (count or stored_count) and count <= stored_count:
        raise PasskeyError("this passkey may have been copied (its counter went back)")
    return count
