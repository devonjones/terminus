"""rpc1: the control port's whole-message encryption on firmware 10.03 (app 3.5.0).

After verify_client, port 4700 accepts only "rpc1:" AES-GCM records (plus the
plaintext allowlist) and closes the connection on any other plaintext request.
From the CC0 spec github.com/zmerlynn/seestar-spec, spec/control/
secure-communication.md, rules R13-R18 (envelope, keys) and R29-R44 (records).
Ported from seestar's independent client (Scripts/seestar_rpc.py), which works
live on 10.03. Older firmware sends no envelope, so nothing is armed and the
link stays plaintext.
"""

import base64
import struct

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PREFIX = "rpc1:"
# R34: methods the scope still takes in plaintext once rpc1 is armed.
PLAIN_OK = frozenset(
    {
        "get_verify_str",
        "verify_client",
        "test_connection",
        "pi_set_ap",
        "pi_get_ap",
        "pi_station_set",
    }
)


def _ctx(*strings):  # R18: each context string as a 2-byte big-endian length, then the bytes
    return b"".join(struct.pack(">H", len(s)) + s for s in strings)


class Rpc1:
    """One connection's rpc1 session, from the 48-byte envelope secret (R16, R29, R30, R38, R41)."""

    def __init__(self, secret):
        if len(secret) != 48:
            raise ValueError(f"rpc1 secret must be 48 bytes, got {len(secret)}")
        self.sid = secret[:16]
        self.keys = {}
        for name, byte in (("c2s", 0), ("s2c", 1)):
            okm = HKDF(
                hashes.SHA256(), 20, salt=secret[:16], info=b"seestar-rpc-v1/json/" + name.encode()
            ).derive(secret[16:])
            self.keys[name] = (AESGCM(okm[:16]), okm[16:], bytes([byte]))
        self.seq = 0

    def _aad(self, byte, header):
        return b"seestar-field-v1" + byte + header + _ctx(b"json", b"", b"", b"")

    def seal(self, text, direction="c2s"):
        aes, prefix, byte = self.keys[direction]
        self.seq += 1
        n = struct.pack(">Q", self.seq)
        header = self.sid + n + prefix + n
        sealed = aes.encrypt(prefix + n, text.encode(), self._aad(byte, header))
        return PREFIX + base64.b64encode(header + sealed).decode()

    def open(self, line, direction="s2c"):
        aes, prefix, byte = self.keys[direction]
        frame = base64.b64decode(line[len(PREFIX) :], validate=True)
        header = frame[:36]
        if header[:16] != self.sid or header[24:28] != prefix:
            raise ValueError("rpc1 record not for this session")
        return aes.decrypt(header[24:36], frame[36:], self._aad(byte, header)).decode()


def arm(key, challenge, reply):
    """The Rpc1 session that verify_client's reply asks for (R32), or None for plaintext."""
    result = reply.get("result") if isinstance(reply, dict) else None
    env = result.get("key_envelope") if isinstance(result, dict) else None
    if not isinstance(env, dict) or env.get("msg_fmt") != "rpc1":
        return None
    label = b"seestar-rpc-envelope-v1:" + challenge.encode()  # R13, R15
    oaep = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=label)
    return Rpc1(key.decrypt(base64.b64decode(env["data"]), oaep))


def wrap(rpc, text, method):
    """The line to send: sealed once armed, unless the method is on the plaintext allowlist."""
    return rpc.seal(text) if rpc is not None and method not in PLAIN_OK else text


def unwrap(rpc, line):
    """A received line as JSON text: rpc1 records opened, plaintext passed through."""
    return rpc.open(line) if rpc is not None and line.startswith(PREFIX) else line
