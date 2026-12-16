"""One database coordinator and a bounded set of independent HTTP calls."""
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait

from django.core.exceptions import ValidationError
from django.db import OperationalError, close_old_connections, connection
from django.db.models import Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .checker_http import HTTPResult, bounded_http
from .checker_jobs import claim_job, maintain_jobs, record_result
from .checker_protocol import MAX_CONCURRENCY
from .checker_secrets import unseal
from .game_targets import classic_game
from .models import CheckerJob, FlagMaterial, Round


@sensitive_variables()
def _prepare(claim):
    if connection.in_atomic_block:
        raise RuntimeError("HTTP checker cannot run inside a database transaction")
    job = CheckerJob.objects.select_related(
        "endpoint", "flag__round__competition", "flag__team_service__service"
    ).get(pk=claim.job_id)
    if job.state != "running" or job.lease != claim.lease or job.lease_until <= timezone.now():
        return HTTPResult("ERROR", "expired")
    endpoint, service = job.endpoint, job.flag.team_service
    if (endpoint.team_service_id != service.pk or endpoint.instance_id != job.instance_id
            or endpoint.port != job.port or service.host_port != job.port
            or endpoint.container_id != job.container_id or service.container_id != job.container_id):
        return HTTPResult("ERROR", "endpoint")
    try:
        token = unseal(endpoint.token_ciphertext, f"endpoint:{endpoint.instance_id}")
        payload = {"port": job.port, "instance": str(job.instance_id), "token": token, "runtime": service.service.runtime,
                   "expires_at": job.flag.round.expires_at.timestamp(), "operation": job.operation,
                   "flag": job.flag_id, "team_service": service.pk, "digest": job.flag.digest,
                   "classic": classic_game(job.flag.round.competition)}
        if job.operation == "put_flag":
            material = FlagMaterial.objects.get(flag=job.flag, expires_at__gt=timezone.now())
            payload["value"] = unseal(material.ciphertext, f"flag:{job.flag_id}")
    except (ValidationError, FlagMaterial.DoesNotExist):
        return HTTPResult("ERROR", "secret")
    return payload


@sensitive_variables()
def execute_claim(claim):
    request = _prepare(claim)
    return request if isinstance(request, HTTPResult) else bounded_http(request)


@sensitive_variables()
def _submit(pool, claim):
    # Resolve the binding and secrets on the coordinator. No Django objects or
    # database connections enter a pool thread or the spawned HTTP process.
    request = _prepare(claim)
    if isinstance(request, HTTPResult):
        complete = Future()
        complete.set_result(request)
        return complete
    return pool.submit(bounded_http, request)


def run_one():
    if connection.in_atomic_block:
        raise RuntimeError("Worker must run outside a database transaction")
    claim = claim_job()
    if claim is None:
        return False
    result = execute_claim(claim)
    record_result(claim, result)
    return True


def _work_due():
    if CheckerJob.objects.filter(state__in=("pending", "running")).exists():
        return True
    return Round.objects.filter(checker_backend="http", competition__status="running").filter(
        Q(state="checking") | Q(state="open", expires_at__lte=timezone.now())).exists()


def _busy(error):
    cause = error.__cause__
    if isinstance(cause, OperationalError):
        cause = cause.__cause__
    return (getattr(cause, "sqlite_errorcode", 0) & 255) in (5, 6)


def serve_queue(stop, *, interval=1, on_idle=None, limit=None, report_progress=False,
                concurrency=1, watch=True):
    """Reserve only free slots. Drain existing claims before a normal stop."""
    if connection.in_atomic_block:
        raise RuntimeError("Worker must run outside a database transaction")
    if not 1 <= concurrency <= MAX_CONCURRENCY:
        raise ValueError("Invalid checker concurrency")
    count = 0
    last_report = None
    active = {}
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="checker-http") as pool:
        while True:
            close_old_connections()
            try:
                # Keep completed futures until their write succeeds. A busy SQLite
                # database must not cause another HTTP request for the same lease.
                for future in list(active):
                    if future.done():
                        record_result(active[future], future.result())
                        del active[future]
                        count += 1

                accepting = not stop.is_set() and (limit is None or count + len(active) < limit)
                if not accepting and not active:
                    break
                if report_progress and (last_report is None or (timezone.now() - last_report).total_seconds() >= 5):
                    from .scheduler import heartbeat
                    heartbeat("worker")
                    last_report = timezone.now()
                    if accepting and len(active) == concurrency:
                        maintain_jobs()
                if accepting and len(active) < concurrency and (not watch or _work_due()) and not stop.is_set():
                    claim = claim_job()
                    if claim:
                        active[_submit(pool, claim)] = claim
                        continue
            except (ValidationError, OperationalError) as error:
                if not watch or not _busy(error) or stop.is_set():
                    raise
                stop.wait(min(interval, .25))
                continue
            if active:
                wait(active, timeout=.5, return_when=FIRST_COMPLETED)
                continue
            if not watch:
                break
            if on_idle and not stop.is_set():
                on_idle()
            stop.wait(interval)
    return count
