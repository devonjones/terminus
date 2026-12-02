import base64
import json

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from terminus import exporter, rpc1
from terminus.exporter import Cache, Poller

SECRET = bytes(range(48))
# The first c2s record for SECRET, from seestar's independent client (seestar_rpc.py,
# written from the same spec), which firmware 10.03 accepted live on 2026-12-01. Pins
# the HKDF info/salt, the 36-byte header and the AAD layout against a second implementation.
FIRST_RECORD = (
    "rpc1:AAECAwQFBgcICQoLDA0ODwAAAAAAAAABYIarFgAAAAAAAAABz1PpLr97KVUDYJBUHi8gCsZJ"
    "G9d4DPriFJoJu3rwaRfb6MJNjg=="
)


def test_seal_matches_the_independent_client():
    assert rpc1.Rpc1(SECRET).seal('{"id":1,"method":"x"}') == FIRST_RECORD


def test_scope_records_open_and_tampering_is_refused():
    scope, me = rpc1.Rpc1(SECRET), rpc1.Rpc1(SECRET)
    line = scope.seal('{"id":5,"result":0}', direction="s2c")
    assert rpc1.unwrap(me, line) == '{"id":5,"result":0}'
    frame = bytearray(base64.b64decode(line[5:]))
    frame[-1] ^= 1
    with pytest.raises(InvalidTag):
        me.open("rpc1:" + base64.b64encode(bytes(frame)).decode())
    with pytest.raises(ValueError):  # another connection's session id
        rpc1.Rpc1(bytes(48)).open(line)


def test_plaintext_allowlist_and_unarmed_links_stay_plain():
    r = rpc1.Rpc1(SECRET)
    assert rpc1.wrap(r, "{}", "get_verify_str") == "{}"
    assert rpc1.wrap(r, "{}", "get_device_state").startswith("rpc1:")
    assert rpc1.wrap(None, "{}", "get_device_state") == "{}"
    assert rpc1.unwrap(None, "rpc1:xyz") == "rpc1:xyz"


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _envelope_reply(key, challenge, secret=SECRET):
    label = b"seestar-rpc-envelope-v1:" + challenge.encode()
    oaep = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=label)
    data = base64.b64encode(key.public_key().encrypt(secret, oaep)).decode()
    return {"id": 2, "code": 0, "result": {"key_envelope": {"msg_fmt": "rpc1", "data": data}}}


def test_arm_unwraps_the_envelope_and_old_firmware_stays_plaintext(key):
    r = rpc1.arm(key, "abc", _envelope_reply(key, "abc"))
    assert r.sid == SECRET[:16]
    assert rpc1.arm(key, "abc", {"id": 2, "code": 0, "result": 0}) is None
    with pytest.raises(ValueError):  # the label binds the envelope to this challenge
        rpc1.arm(key, "other", _envelope_reply(key, "abc"))


def test_exporter_arms_rpc1_and_reads_an_encrypted_state(key):
    c = Cache()
    p = Poller("scope", c, key=key)
    p.signed, p.verify_id = "abc", 2
    p.handle(json.dumps(_envelope_reply(key, "abc")), now=1.0)
    assert p.authed and p.rpc is not None
    p.pending = (7, 1.0)
    scope = rpc1.Rpc1(SECRET)
    p.handle(scope.seal(json.dumps({"id": 7, "result": {"pi_status": {"temp": 50}}}), "s2c"), 2.0)
    assert c.state == {"pi_status": {"temp": 50}} and c.last_success == 2.0


def test_sigterm_exits_cleanly(monkeypatch):
    monkeypatch.setattr(exporter.signal, "signal", lambda *a: None)
    with pytest.raises(SystemExit) as e:
        exporter._stop(15, None)
    assert e.value.code == 0
