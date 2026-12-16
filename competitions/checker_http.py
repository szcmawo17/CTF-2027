"""Fixed loopback protocol, no Django/DB imports; also runs in a child process."""
import hashlib
import hmac
import http.client
import json
import multiprocessing
import secrets
import socket
from dataclasses import dataclass
from threading import Lock

from .checker_protocol import CheckerStatus, ProtocolFailure
from .checker_scenarios import SCENARIOS
from .public_checker import PublicPage
from training_service.defense_protocol import proof

HTTP_BUDGET = 8  # Hard parent-enforced wall-clock limit, including headers/body.
# spawn inspects other children's handles during startup. Another thread must
# not close a handle while it is inspected. Never hold this lock over HTTP.
_process_handles = Lock()


@dataclass(frozen=True)
class HTTPResult:
    status: str
    code: str = ""
    retryable: bool = False


class HTTPChecker:
    def __init__(self, port, instance_id, token, expires_at, runtime="training_http", *, classic=False):
        self.runtime = runtime
        self.classic = classic
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ProtocolFailure("ERROR", "endpoint")
        self.port, self.instance_id = port, str(instance_id)
        self.token, self.expires_at = token, expires_at

    def _post(self, path, data, authenticated=True, timeout=2):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            headers = {"Content-Type": "application/json"}
            if authenticated:
                headers["Authorization"] = "Bearer " + self.token
            conn.request("POST", path, json.dumps(data), headers)
            response = conn.getresponse()
            body = response.read(4097)
            if len(body) > 4096:
                raise ProtocolFailure("MUMBLE", "response")
            if response.status in (401, 403):
                raise ProtocolFailure("ERROR", "authentication")
            if response.status != 200:
                raise ProtocolFailure("MUMBLE", "response")
            value = json.loads(body)
            if not isinstance(value, dict):
                raise ValueError
            return value
        except ConnectionRefusedError:
            raise ProtocolFailure("DOWN", "unreachable") from None
        except (socket.timeout, TimeoutError):
            # PUT may have reached the service. Retry the same idempotency key.
            raise ProtocolFailure("ERROR", "timeout", True) from None
        except (ConnectionError, http.client.HTTPException):
            raise ProtocolFailure("ERROR", "transport", True) from None
        except (ValueError, UnicodeError):
            raise ProtocolFailure("MUMBLE", "response") from None
        except OSError:
            raise ProtocolFailure("ERROR", "transport", True) from None
        finally:
            conn.close()

    def _identify(self, timeout=2):
        # Do not disclose bearer credentials/flags to a replaced host process.
        nonce = secrets.token_hex(32)
        data = self._post("/checker/challenge", {"nonce": nonce}, authenticated=False, timeout=timeout)
        proof = hmac.new(self.token.encode(), (self.instance_id + ":" + nonce).encode(), hashlib.sha256).hexdigest()
        if data.get("instance") != self.instance_id or not isinstance(data.get("proof"), str) or not hmac.compare_digest(data["proof"], proof):
            raise ProtocolFailure("ERROR", "identity")

    def put_flag(self, team_service_id, flag_id, value):
        self._identify()
        record = {"id": flag_id, "value": value, "expires_at": self.expires_at}
        if self.classic:
            record["classic"] = True
        data = self._post("/checker/put", record)
        if self.classic and data.get("classic") is not True:
            raise ProtocolFailure("ERROR", "classic_image")
        return CheckerStatus.OK if data.get("stored") is True else CheckerStatus.MUMBLE

    def get_flag(self, team_service_id, flag_id, expected_digest):
        self._identify()
        data = self._post("/checker/get", {"id": flag_id, "classic": True} if self.classic else {"id": flag_id})
        value = data.get("value")
        if not isinstance(value, str) or len(value) != 69:
            return CheckerStatus.MUMBLE
        digest = hashlib.sha256(value.encode()).hexdigest()
        return CheckerStatus.OK if hmac.compare_digest(digest, expected_digest) else CheckerStatus.MUMBLE

    def memo(self, action, **data):
        try:
            return self._post("/memos/" + action, data, authenticated=False)
        except ProtocolFailure as error:
            if error.code in ("response", "authentication"):
                raise ProtocolFailure("MUMBLE", "memo") from None
            raise

    def read_public(self, path, code, media_type):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request("GET", path, headers={"Accept": media_type})
            response = conn.getresponse()
            body = response.read(16385)
            if (response.status != 200 or len(body) > 16384
                    or response.headers.get_content_type() != media_type):
                raise ProtocolFailure("MUMBLE", code)
            return body
        except ConnectionRefusedError:
            raise ProtocolFailure("DOWN", "unreachable") from None
        except (ValueError, AssertionError):
            raise ProtocolFailure("MUMBLE", code) from None
        except (OSError, http.client.HTTPException):
            raise ProtocolFailure("ERROR", "transport", True) from None
        finally:
            conn.close()

    def public_page(self, path, code):
        body = self.read_public(path, code, "text/html")
        page = PublicPage()
        try:
            page.feed(body.decode("utf-8"))
            page.close()
        except (ValueError, AssertionError):
            raise ProtocolFailure("MUMBLE", code) from None
        return page

    def check_service(self, team_service_id):
        self._identify(timeout=3)
        check_public = SCENARIOS.get(self.runtime)
        if check_public is None:
            raise ProtocolFailure("ERROR", "checker")
        check_public(self)
        return CheckerStatus.OK

    def detail(self, listing, title, allowed, code="public_detail"):
        page = self.public_page(listing, "public_list")
        if (title, allowed) not in page.links:
            raise ProtocolFailure("MUMBLE", "public_list")
        detail = self.public_page(allowed, code)
        if ("h1", title) not in detail.fields:
            raise ProtocolFailure("MUMBLE", code)
        return detail

    def apply_defense(self, runtime):
        nonce = secrets.token_hex(32)
        data = self._post("/defense/apply", {
            "nonce": nonce, "proof": proof(self.token, "apply", self.instance_id, runtime, nonce),
        }, authenticated=False)
        expected = proof(self.token, "confirmed", self.instance_id, runtime, nonce)
        signature = data.get("proof")
        if not isinstance(signature, str) or not hmac.compare_digest(signature, expected):
            raise ProtocolFailure("ERROR", "identity")
        return CheckerStatus.OK


def perform_http(payload):
    """Private worker entry point; payload must come from a claimed DB job."""
    try:
        runtime = payload.get("runtime", "training_http")
        if runtime not in SCENARIOS:
            return HTTPResult("ERROR", "checker")
        checker = HTTPChecker(payload["port"], payload["instance"], payload["token"], payload["expires_at"],
                              runtime, classic=payload.get("classic", False))
        op = payload["operation"]
        if op == "put_flag":
            status = checker.put_flag(payload["team_service"], payload["flag"], payload["value"])
        elif op == "get_flag":
            status = checker.get_flag(payload["team_service"], payload["flag"], payload["digest"])
        elif op == "check_service":
            status = checker.check_service(payload["team_service"])
        elif op == "apply_defense":
            status = checker.apply_defense(payload["runtime"])
        else:
            return HTTPResult("ERROR", "operation")
        return HTTPResult(status.value)
    except ProtocolFailure as error:
        return HTTPResult(error.status, error.code, error.retryable)
    except Exception:
        return HTTPResult("ERROR", "checker")


def _child(send, payload):
    try:
        send.send(perform_http(payload))
    finally:
        send.close()


def bounded_http(payload):
    """A stalled socket/header cannot hold the worker indefinitely.

    Termination does not prove that a PUT did not occur. Recovery is bounded
    at-least-once with the same flag ID/value, never a fresh flag on retry.
    """
    result = bounded_call(_child, payload, HTTP_BUDGET)
    return result if isinstance(result, HTTPResult) else HTTPResult("ERROR", "checker")


def bounded_call(target, payload, budget):
    """Run one trusted local transport in a short-lived, time-limited child."""
    context = multiprocessing.get_context("spawn")
    receive, send = context.Pipe(duplex=False)
    process = context.Process(target=target, args=(send, payload), daemon=True)
    try:
        try:
            with _process_handles:
                process.start()
        except OSError:
            return HTTPResult("ERROR", "worker_exit", True)
        send.close()
        try:
            if receive.poll(budget):
                result = receive.recv()
                return result
        except (EOFError, OSError):
            return HTTPResult("ERROR", "worker_exit", True)
        return HTTPResult("ERROR", "timeout", True)
    finally:
        try:
            if process.pid is not None:
                process.join(timeout=0.2)
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=2)
                if process.is_alive():
                    process.kill()
                    process.join(timeout=2)
                if process.is_alive():
                    # Do not continue to the next job with an uncontained child.
                    raise RuntimeError("HTTP child did not stop; worker must stop")
                with _process_handles:
                    process.close()  # Release Windows process handles as well.
        finally:
            receive.close()
            send.close()
