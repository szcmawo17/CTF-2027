"""Transport for the participant gateway. No Django session or user-provided origin."""
import http.client
import re
from dataclasses import dataclass
from urllib.parse import urlencode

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


def gateway_child(send, payload):
    with send:
        try:
            reply = fetch_public(**payload)
        except (OSError, ValueError, ProtocolFailure, http.client.HTTPException):
            reply = None
        send.send(reply)
