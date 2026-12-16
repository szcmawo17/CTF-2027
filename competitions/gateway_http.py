"""Transport for the participant gateway. No Django session or user-provided origin."""
import hmac
import http.client
import json
import re
import time
from dataclasses import dataclass
from urllib.parse import urlencode

from training_service import arena_protocol

from .checker_http import HTTPChecker
from .checker_protocol import ProtocolFailure


MAX_RESPONSE = 64 * 1024
GET_ROUTES = {
    "training_http": r"/(?:read/[0-9]{1,18}|notes(?:/[0-9]{1,18})?|memos)?",
    "catalog_http": r"/(?:catalog|product|compare)?",
    "release_http": r"/(?:SHA256SUMS|(?:downloads|releases)/(?:field-guide|inventory)\.txt)?",
}
POST_ROUTES = {
    "training_http": r"/memos/(?:save|read|update|delete|share|revoke)",
    "release_http": r"/releases/(?:field-guide|inventory)\.txt/verify",
}


def allowed(runtime, method, path):
    routes = GET_ROUTES if method == "GET" else POST_ROUTES if method == "POST" else {}
    return runtime in routes and re.fullmatch(routes[runtime], path) is not None


@dataclass(frozen=True)
class PublicReply:
    status: int
    content_type: str
    body: bytes


def fetch_public(port, instance, token, runtime, method, path, values):
    if not allowed(runtime, method, path):
        return None
    HTTPChecker(port, instance, token, None, runtime)._identify()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    body = None
    headers = {}
    if method == "POST":
        body = urlencode(values)
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Origin": f"http://127.0.0.1:{port}"}
    elif values:
        path += "?" + urlencode(values)
    try:
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        if response.status not in (200, 400, 403, 404, 409, 429):
            return None
        data = response.read(MAX_RESPONSE + 1)
        if not data or len(data) > MAX_RESPONSE:
            return None
        return PublicReply(response.status, response.headers.get_content_type(), data)
    finally:
        connection.close()


def fetch_arena(port, instance, token, runtime, record, action, ref):
    """A signed read on a single registered game record. No forwarded credentials."""
    if not arena_protocol.allowed(runtime, action, ref):
        return None
    HTTPChecker(port, instance, token, None, runtime)._identify()
    message = arena_protocol.make_request(token, instance, runtime, action, record, ref)
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("POST", "/arena/" + action, json.dumps(message), {"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status not in (200, 403, 404, 409):
            return None
        data = response.read(MAX_RESPONSE + 1)
        expected_type = "application/octet-stream" if action == "download" and response.status == 200 else "text/html"
        proof = response.getheader("X-Game-Proof", "")
        if (not data or len(data) > MAX_RESPONSE or time.time() >= message["until"]
                or response.headers.get_content_type() != expected_type or not proof.isascii()
                or not hmac.compare_digest(proof, arena_protocol.sign_reply(
                    token, instance, runtime, action, message, response.status, data))):
            return None
        return PublicReply(response.status, expected_type, data)
    finally:
        connection.close()


def gateway_child(send, payload):
    with send:
        try:
            reply = fetch_arena(**payload) if "record" in payload else fetch_public(**payload)
        except (OSError, ValueError, ProtocolFailure, http.client.HTTPException):
            reply = None
        send.send(reply)
