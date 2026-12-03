"""Signing in to the website: a link, a password, or a passkey."""

import hashlib
import json
import re
import struct
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from agent.passkeys import PasskeyError, b64u, cbor_decode
from agent.web import Site, login_link
from tests.test_web import NOW, home, set_up  # noqa: F401  (home is a fixture)

SITE = "https://hester.example.com"
RP = "hester.example.com"


# ------------------------------------------------------------------ a fake authenticator


def cbor(x) -> bytes:
    def head(major, n):
        if n < 24:
            return bytes([major << 5 | n])
        for info, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
            if n < 1 << (8 * size):
                return bytes([major << 5 | info]) + n.to_bytes(size, "big")
    if isinstance(x, bool):
        return bytes([0xF5 if x else 0xF4])
    if isinstance(x, int):
        return head(0, x) if x >= 0 else head(1, -1 - x)
    if isinstance(x, bytes):
        return head(2, len(x)) + x
    if isinstance(x, str):
        return head(3, len(x.encode())) + x.encode()
    if isinstance(x, list):
        return head(4, len(x)) + b"".join(cbor(v) for v in x)
    if isinstance(x, dict):
        return head(5, len(x)) + b"".join(cbor(k) + cbor(v) for k, v in x.items())
    raise TypeError(x)


class Authenticator:
    def __init__(self, rp=RP, origin=SITE):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.id = b"cred-" + hashlib.sha256(str(id(self)).encode()).digest()[:16]
        self.rp, self.origin, self.count = rp, origin, 0

    def cose(self) -> bytes:
        n = self.key.public_key().public_numbers()
        return cbor({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})

    def auth_data(self, flags=0x05, attested=False) -> bytes:
        self.count += 1
        ad = hashlib.sha256(self.rp.encode()).digest() + bytes([flags | (0x40 if attested else 0)])
        ad += struct.pack(">I", self.count)
        if attested:
            ad += b"\0" * 16 + struct.pack(">H", len(self.id)) + self.id + self.cose()
        return ad

    def client(self, kind, challenge, origin=None) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin or self.origin}).encode()

    def create(self, challenge) -> dict:
        att = cbor({"fmt": "none", "attStmt": {}, "authData": self.auth_data(attested=True)})
        return {"cred": b64u(self.id), "client": b64u(self.client("webauthn.create", challenge)), "att": b64u(att)}

    def get(self, challenge, flags=0x05, origin=None) -> dict:
        ad = self.auth_data(flags)
        cd = self.client("webauthn.get", challenge, origin)
        sig = self.key.sign(ad + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
        return {"cred": b64u(self.id), "client": b64u(cd), "auth": b64u(ad), "sig": b64u(sig)}


# ------------------------------------------------------------------ helpers


def post(site, path, form, cookie=None, same_origin=True):
    form = dict(form)
    if cookie:
        form["csrf"] = site.csrf(cookie)
    return site.respond("POST", path, {}, form, cookie, same_origin, RP, https=True)


def get(site, path, cookie=None, query=None):
    return site.respond("GET", path, query or {}, {}, cookie, True, RP, https=True)


def cookie_of(extra):
    return extra["Set-Cookie"].split(";")[0].split("=", 1)[1]


@pytest.fixture
def https_home(home, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HESTER_URL", SITE)
    return home


# ------------------------------------------------------------------ password


def test_a_password_set_on_the_website_signs_you_in(home):  # noqa: F811
    b = set_up(home)
    _, body, _ = b.get("/signed-out")  # signed in: goes home
    status, body, _ = b.post("/security/password", {"new": "short", "again": "short"})
    assert "12 characters" in body and not home.access.has_password()
    b.post("/security/password", {"new": "correct horse battery", "again": "correct horse battery"})
    assert home.access.has_password()
    _, body, _ = b.get("/settings")
    assert "<small>Signing in</small><b>password, a link from the server</b>" in body

    site = Site(home)
    _, body, _ = site.respond("GET", "/signed-out", {}, {}, None, True)
    assert 'name="password"' in body and "./hester link" in body
    status, body, _ = site.respond("POST", "/login", {}, {"password": "wrong password!!"}, None, True)
    assert status == 200 and "Wrong password" in body
    status, _, extra = site.respond("POST", "/login", {}, {"password": "correct horse battery"}, None, True)
    assert status == 303 and home.access.session_ok(cookie_of(extra), NOW)
    # from another site: refused, even with the right password
    status, _, _ = site.respond("POST", "/login", {}, {"password": "correct horse battery"}, None, False)
    assert status == 403


def test_changing_or_removing_the_password_needs_the_current_one(home):  # noqa: F811
    b = set_up(home)
    b.post("/security/password", {"new": "first password 1", "again": "first password 1"})
    _, body, _ = b.post("/security/password", {"current": "nope", "new": "second password 2",
                                                 "again": "second password 2"})
    assert "current password is wrong" in body
    assert home.access.password_ok("first password 1", NOW)
    _, body, _ = b.post("/security/password/remove", {"current": "nope"})
    assert home.access.has_password()
    status, _, _ = b.post("/security/password/remove", {"current": "first password 1"})
    assert status == 303 and not home.access.has_password()


def test_too_many_wrong_passwords_stop_password_sign_in_for_a_while(home):  # noqa: F811
    home.access.set_password("the right password")
    site = Site(home)
    for _ in range(10):
        site.respond("POST", "/login", {}, {"password": "guess guess guess"}, None, True)
    _, body, _ = site.respond("POST", "/login", {}, {"password": "the right password"}, None, True)
    assert "Too many wrong passwords" in body
    # a link still works
    code = login_link(home, "http://x").split("code=")[1]
    status, _, _ = site.respond("POST", "/login", {}, {"code": code}, None, True)
    assert status == 303
    # and after 15 minutes, the password again
    home.clock["now"] = NOW + timedelta(minutes=16)
    status, _, _ = site.respond("POST", "/login", {}, {"password": "the right password"}, None, True)
    assert status == 303


def test_no_password_means_no_password_sign_in(home):  # noqa: F811
    site = Site(home)
    _, body, _ = site.respond("GET", "/signed-out", {}, {}, None, True)
    assert 'name="password"' not in body
    _, body, _ = site.respond("POST", "/login", {}, {"password": ""}, None, True)
    assert "Wrong password" in body


# ------------------------------------------------------------------ passkeys


def add_passkey(home, site, cookie, auth, name="my phone"):  # noqa: F811
    _, body, extra = get(site, "/security/passkey/options", cookie)
    assert extra["Content-Type"] == "application/json"
    o = json.loads(body)
    assert o["rp"] == RP
    return post(site, "/security/passkey", {"name": name, **auth.create(o["challenge"])}, cookie)


def test_a_passkey_signs_you_in(https_home):
    b = set_up(https_home)
    site, auth = Site(https_home), Authenticator()
    status, _, extra = add_passkey(https_home, site, b.cookie, auth)
    assert status == 303 and extra["Location"] == "/security?done=passkey"
    assert [k["name"] for k in https_home.access.passkeys()] == ["my phone"]

    _, body, _ = get(site, "/signed-out")
    assert "Sign in with a passkey" in body
    o = json.loads(get(site, "/login/passkey/options")[1])
    status, _, extra = post(site, "/login/passkey", auth.get(o["challenge"]))
    assert status == 303 and "; Secure" in extra["Set-Cookie"]
    assert https_home.access.session_ok(cookie_of(extra), NOW)
    assert https_home.access.passkeys()[0]["used"]


def test_a_passkey_answer_works_once_and_only_for_this_site(https_home):
    b = set_up(https_home)
    site, auth = Site(https_home), Authenticator()
    add_passkey(https_home, site, b.cookie, auth)

    o = json.loads(get(site, "/login/passkey/options")[1])
    answer = auth.get(o["challenge"])
    assert post(site, "/login/passkey", answer)[0] == 303
    _, body, _ = post(site, "/login/passkey", answer)  # replayed
    assert "That passkey" in body

    o = json.loads(get(site, "/login/passkey/options")[1])
    _, body, _ = post(site, "/login/passkey", auth.get(o["challenge"], origin="https://evil.example"))
    assert "another site" in body

    o = json.loads(get(site, "/login/passkey/options")[1])
    _, body, _ = post(site, "/login/passkey", auth.get(o["challenge"], flags=0x01))  # no fingerprint/PIN
    assert "check it&#x27;s you" in body

    o = json.loads(get(site, "/login/passkey/options")[1])
    stranger = Authenticator()
    _, body, _ = post(site, "/login/passkey", stranger.get(o["challenge"]))
    assert "on this site (it may" in body

    o = json.loads(get(site, "/login/passkey/options")[1])
    forged = auth.get(o["challenge"])
    forged["sig"] = stranger.get(o["challenge"])["sig"]
    _, body, _ = post(site, "/login/passkey", forged)
    assert "signature" in body


def test_a_passkey_can_be_removed_and_reset_login_clears_everything(https_home):
    b = set_up(https_home)
    site, auth = Site(https_home), Authenticator()
    add_passkey(https_home, site, b.cookie, auth)
    kid = https_home.access.passkeys()[0]["id"]
    post(site, "/security/passkey/remove", {"id": kid}, b.cookie)
    assert https_home.access.passkeys() == []

    add_passkey(https_home, site, b.cookie, auth)
    https_home.access.set_password("a long password")
    https_home.access.reset_login()
    assert not https_home.access.has_password() and https_home.access.passkeys() == []
    assert not https_home.access.session_ok(b.cookie, NOW)


def test_passkeys_need_the_site_on_https(home):  # noqa: F811
    b = set_up(home)
    _, body, _ = b.get("/security")
    assert "Passkeys need the site on HTTPS" in body and "addpk" not in body
    site = Site(home)
    assert site.respond("GET", "/login/passkey/options", {}, {}, None, True)[0] == 404
    assert site.respond("GET", "/security/passkey/options", {}, {}, b.cookie, True)[0] == 404


def test_adding_a_passkey_needs_this_sites_form_token(https_home):
    b = set_up(https_home)
    site, auth = Site(https_home), Authenticator()
    o = json.loads(get(site, "/security/passkey/options", b.cookie)[1])
    status, _, _ = site.respond("POST", "/security/passkey", {}, auth.create(o["challenge"]), b.cookie, True,
                                RP, https=True)
    assert status == 403 and https_home.access.passkeys() == []


def test_cbor_reader_refuses_odd_input():
    assert cbor_decode(cbor({"a": [1, -2, b"x"]}))[0] == {"a": [1, -2, b"x"]}
    for bad in (b"", b"\x5f", b"\x9f", b"\x58\xff", b"\x81" * 20 + b"\x01"):
        with pytest.raises(PasskeyError):
            cbor_decode(bad)


def test_the_security_page_never_shows_secrets(https_home):
    b = set_up(https_home)
    b.post("/security/password", {"new": "correct horse battery", "again": "correct horse battery"})
    _, body, _ = b.get("/security")
    assert "correct horse battery" not in body and not re.search(r"scrypt\$", body)
