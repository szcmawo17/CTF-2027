"""Instance-bound signatures for the single built-in, one-way policy change."""
import hashlib
import hmac


def proof(token, phase, instance, runtime, nonce):
    message = f"defense-v1:{phase}:{instance}:{runtime}:{nonce}".encode("ascii")
    return hmac.new(token.encode("ascii"), message, hashlib.sha256).hexdigest()
