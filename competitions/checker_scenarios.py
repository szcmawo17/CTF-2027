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
        updated = sample + " (revised)"
        if client.memo("update", key=key, body=updated).get("updated") is not True:
            raise ProtocolFailure("MUMBLE", "memo")
        if client.memo("read", key=key).get("body") != updated:
            raise ProtocolFailure("MUMBLE", "memo")
    finally:
        if client.memo("delete", key=key).get("deleted") is not True:
            raise ProtocolFailure("MUMBLE", "memo")


def check_catalog(client: PublicServiceClient):
    detail = client.detail("/?q=atlas", "Atlas", "/product?name=Atlas")
    if ("Вес", "240 г") not in detail.rows:
        raise ProtocolFailure("MUMBLE", "public_detail")
    comparison = client.public_page("/compare?name=Atlas&name=Pocket+compass&qty=2&qty=3&limit=700", "comparison")
    if (("Вес", "240 г", "48 г") not in comparison.rows
            or ("output", "624 г") not in comparison.fields or ("output", "76 г") not in comparison.fields):
        raise ProtocolFailure("MUMBLE", "comparison")


def check_releases(client: PublicServiceClient):
    name = "field-guide.txt"
    detail = client.detail("/", name, "/releases/" + name, "manifest")
    # The checker's references are independent of the mutable archive and its manifest.
    references = {name: b"Field guide, edition 1\n", "inventory.txt": b"Notebook\nCompass\n"}
    digests = {filename: hashlib.sha256(body).hexdigest() for filename, body in references.items()}
    if (("code", digests[name]) not in detail.fields or ("Скачать", "/downloads/" + name) not in detail.links
            or ("Манифест SHA256SUMS", "/SHA256SUMS") not in detail.links):
        raise ProtocolFailure("MUMBLE", "manifest")
    manifest = client.read_public("/SHA256SUMS", "manifest", "text/plain")
    expected_lines = [f"{digest}  {filename}".encode("ascii") for filename, digest in digests.items()]
    if sorted(manifest.splitlines()) != sorted(expected_lines):
        raise ProtocolFailure("MUMBLE", "manifest")
    for filename, digest in digests.items():
        body = client.read_public("/downloads/" + filename, "manifest", "application/octet-stream")
        if hashlib.sha256(body).hexdigest() != digest:
            raise ProtocolFailure("MUMBLE", "manifest")


SCENARIOS: dict[str, Callable[[PublicServiceClient], None]] = {
    "training_http": check_notes, "catalog_http": check_catalog, "release_http": check_releases,
}
