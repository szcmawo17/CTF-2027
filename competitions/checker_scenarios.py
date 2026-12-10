"""Fixed functional scenarios. Each callback uses only its assigned instance."""
import hashlib
import re
import secrets
from collections.abc import Callable
from typing import Protocol

from .checker_protocol import ProtocolFailure
from .public_checker import PublicPage


class PublicServiceClient(Protocol):
    def detail(self, listing: str, title: str, allowed: str, code: str = "public_detail") -> PublicPage: ...
    def memo(self, action: str, **data: str) -> dict: ...
    def public_page(self, path: str, code: str) -> PublicPage: ...
    def read_public(self, path: str, code: str, media_type: str) -> bytes: ...


def check_notes(client: PublicServiceClient):
    detail = client.detail("/", "Field notes", "/read/0")
    if ("article", "Welcome to Notes") not in detail.fields:
        raise ProtocolFailure("MUMBLE", "public_detail")
    sample = "Field note " + secrets.token_hex(12)
    key = client.memo("save", body=sample).get("key")
    if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key):
        raise ProtocolFailure("MUMBLE", "memo")
    try:
        if client.memo("read", key=key).get("body") != sample:
            raise ProtocolFailure("MUMBLE", "memo")
    finally:
        if client.memo("delete", key=key).get("deleted") is not True:
            raise ProtocolFailure("MUMBLE", "memo")


def check_catalog(client: PublicServiceClient):
    detail = client.detail("/?q=atlas", "Atlas", "/product?name=Atlas")
    if ("Вес", "240 г") not in detail.rows:
        raise ProtocolFailure("MUMBLE", "public_detail")
    comparison = client.public_page("/compare?name=Atlas&name=Pocket+compass", "comparison")
    if (("Вес", "240 г", "48 г") not in comparison.rows
            or ("output", "288 г") not in comparison.fields):
        raise ProtocolFailure("MUMBLE", "comparison")


def check_releases(client: PublicServiceClient):
    name = "field-guide.txt"
    detail = client.detail("/", name, "/releases/" + name, "manifest")
    expected = hashlib.sha256(b"Field guide, edition 1\n").hexdigest()
    path = "/downloads/" + name
    if ("code", expected) not in detail.fields or ("Скачать", path) not in detail.links:
        raise ProtocolFailure("MUMBLE", "manifest")
    body = client.read_public(path, "manifest", "application/octet-stream")
    if hashlib.sha256(body).hexdigest() != expected:
        raise ProtocolFailure("MUMBLE", "manifest")


SCENARIOS: dict[str, Callable[[PublicServiceClient], None]] = {
    "training_http": check_notes, "catalog_http": check_catalog, "release_http": check_releases,
}
