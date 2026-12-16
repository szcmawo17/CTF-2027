"""Read-only game messages shared by the gateway and the lab image. No Django imports."""
import hashlib
import hmac
import json
import re
import secrets
import time

# The value is the fragment a successful operation can display. Zero means navigation.
ACTIONS = {
    "training_http": {"index": 0, "shared": 0, "brief": 1, "appendix": 2},
    "catalog_http": {"index": 0, "lookup": 0, "lot": 1, "quote": 2},
    "release_http": {"index": 0, "manifest": 1, "download": 2},
}
LIFETIME = 6


def allowed(runtime, action, ref):
    if action not in ACTIONS.get(runtime, {}) or not isinstance(ref, str):
        return False
    if action in ("index", "shared"):
        return ref == ""
    return bool(re.fullmatch(r"[a-z0-9-]{1,24}", ref))


def _sign(token, direction, instance, runtime, action, fields):
    # Domain separation from checker challenge/response and one-way defense requests.
    body = json.dumps([direction, str(instance), runtime, action, fields], sort_keys=True,
                      separators=(",", ":"), ensure_ascii=True)
    key = hmac.digest(token.encode("ascii"), b"ctf-classic-read-v1", "sha256")
    return hmac.new(key, body.encode("ascii"), hashlib.sha256).hexdigest()


def make_request(token, instance, runtime, action, record, ref):
    fields = {"record": record, "ref": ref, "nonce": secrets.token_hex(16),
              "until": int(time.time()) + LIFETIME}
    return dict(fields, proof=_sign(token, "request", instance, runtime, action, fields))


def authentic_request(token, instance, runtime, action, message):
    if not isinstance(message, dict) or set(message) != {"record", "ref", "nonce", "until", "proof"}:
        return False
    fields = message.copy()
    proof = fields.pop("proof")
    now = time.time()
    return (type(fields["record"]) is int and 0 < fields["record"] < 2**63
            and type(fields["until"]) is int and now < fields["until"] <= now + LIFETIME
            and allowed(runtime, action, fields["ref"])
            and isinstance(fields["nonce"], str) and bool(re.fullmatch("[0-9a-f]{32}", fields["nonce"]))
            and isinstance(proof, str) and proof.isascii()
            and hmac.compare_digest(proof, _sign(token, "request", instance, runtime, action, fields)))


def sign_reply(token, instance, runtime, action, message, status, body):
    return _sign(token, "reply", instance, runtime, action,
                 [message["proof"], status, hashlib.sha256(body).hexdigest()])
