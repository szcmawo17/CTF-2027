"""Trusted local worker. Claim/execute/record can later use another transport."""
from django.core.exceptions import ValidationError
from django.db import OperationalError, close_old_connections, connection
from django.db.models import Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .checker_http import HTTPResult, bounded_http
from .checker_jobs import claim_job, record_result
from .checker_secrets import unseal
from .models import CheckerJob, FlagMaterial, Round


@sensitive_variables()
def execute_claim(claim):
    if connection.in_atomic_block:
        raise RuntimeError("HTTP checker cannot run inside a database transaction")
    job = CheckerJob.objects.select_related("endpoint", "flag__round", "flag__team_service__service").get(pk=claim.job_id)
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
                   "flag": job.flag_id, "team_service": service.pk, "digest": job.flag.digest}
        if job.operation == "put_flag":
            material = FlagMaterial.objects.get(flag=job.flag, expires_at__gt=timezone.now())
            payload["value"] = unseal(material.ciphertext, f"flag:{job.flag_id}")
    except (ValidationError, FlagMaterial.DoesNotExist):
        return HTTPResult("ERROR", "secret")
    return bounded_http(payload)


def run_one():
    if connection.in_atomic_block:
        raise RuntimeError("Worker must run outside a database transaction")
    claim = claim_job()
    if claim is None:
        return False
    result = execute_claim(claim)
    record_result(claim, result)
    return True


def serve_queue(stop, *, interval=1, on_idle=None, limit=None, report_progress=False):
    """Continue across empty queues and later rounds. Stop between claimed jobs."""
    count = 0
    last_report = None
    while not stop.is_set() and (limit is None or count < limit):
        close_old_connections()
        try:
            if report_progress and (last_report is None or (timezone.now() - last_report).total_seconds() >= 5):
                from .scheduler import heartbeat
                heartbeat("worker")
                last_report = timezone.now()
            due = Round.objects.filter(checker_backend="http", competition__status="running").filter(
                Q(state="checking") | Q(state="open", expires_at__lte=timezone.now()))
            worked = (CheckerJob.objects.filter(state__in=("pending", "running")).exists() or due.exists()) and run_one()
        except (ValidationError, OperationalError) as error:
            # SQLite contention can also occur while recording a completed request.
            # Its committed lease remains authoritative if the write failed.
            cause = error.__cause__
            if isinstance(cause, OperationalError):
                cause = cause.__cause__
            if (getattr(cause, "sqlite_errorcode", 0) & 255) not in (5, 6):
                raise
            stop.wait(interval)
            continue
        if worked:
            count += 1
        else:
            if on_idle and not stop.is_set():
                on_idle()
            stop.wait(interval)
    return count
