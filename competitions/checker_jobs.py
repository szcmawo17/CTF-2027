"""Transport-neutral queue operations. No network calls in this module."""
import uuid
from dataclasses import dataclass
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .checker_http import HTTPResult
from .checker_secrets import seal
from .models import CheckerEndpoint, CheckerJob, CheckerRun, FlagMaterial, Round
from .mutation import serialized_mutation

LEASE_SECONDS = 20
MAX_ATTEMPTS = 3
CHECK_GRACE_SECONDS = 60
TERMINAL = ("done", "expired")
SAFE_CODES = {"memo", "manifest", "comparison", "public_list", "public_detail", "", "unreachable", "response",
              "authentication", "identity", "timeout", "transport", "checker", "worker_exit", "endpoint",
              "secret", "expired", "lease_exhausted", "put_failed", "classic_image"}


def _new_job(flag, endpoint, operation, deadline):
    return CheckerJob.objects.create(
        flag=flag, endpoint=endpoint, instance_id=endpoint.instance_id,
        port=endpoint.port, container_id=endpoint.container_id,
        operation=operation, deadline=deadline,
    )


@sensitive_variables()
def queue_install(flag, value):
    """Called by open_round while holding the mutation transaction."""
    service = flag.team_service
    endpoint = CheckerEndpoint.objects.filter(team_service=service).first()
    if (service.service.runtime not in service.service.HTTP_RUNTIMES or endpoint is None or not endpoint.container_id
            or endpoint.container_id != service.container_id or endpoint.port != service.host_port):
        raise ValidationError("Для HTTP-раунда нужны подготовленные экземпляры учебного сервиса.")
    FlagMaterial.objects.create(flag=flag, ciphertext=seal(value, f"flag:{flag.pk}"), expires_at=flag.round.expires_at)
    CheckerRun.objects.create(flag=flag, put_status="")
    _new_job(flag, endpoint, "put_flag", flag.round.expires_at)


def _terminal(job, result, code, now, state="done"):
    job.state, job.result, job.error_code, job.finished_at = state, result, code, now
    job.save(update_fields=["state", "result", "error_code", "finished_at"])
    if job.operation == "put_flag":
        flag = job.flag
        flag.state = "installed" if result == "OK" else "rejected"
        flag.save(update_fields=["state"])
        CheckerRun.objects.filter(flag=flag).update(put_status=result)
        FlagMaterial.objects.filter(flag=flag).delete()


def _expire_jobs(now):
    due = (Q(state__in=["pending", "running"], deadline__lte=now)
           | Q(state="running", lease_until__lte=now, attempts__gte=MAX_ATTEMPTS))
    for job in CheckerJob.objects.filter(due).select_related("flag"):
        if job.deadline <= now:
            _terminal(job, "ERROR", "expired", now, "expired")
        elif job.state == "running" and job.lease_until <= now and job.attempts >= MAX_ATTEMPTS:
            _terminal(job, "ERROR", "lease_exhausted", now)
    FlagMaterial.objects.filter(expires_at__lte=now).delete()


def begin_checks(game_round, now=None):
    """No HTTP, never cancels an active PUT to allow an early finish."""
    now = now or timezone.now()
    if game_round.state != "open":
        raise ValidationError("Раунд уже завершён или проверки уже запущены.")
    if CheckerJob.objects.filter(flag__round=game_round, operation="put_flag").exclude(state__in=TERMINAL).exists():
        raise ValidationError("Установка флагов ещё не завершена. Дождитесь worker или дедлайна.")
    deadline = min(now + timedelta(seconds=CHECK_GRACE_SECONDS), game_round.expires_at + timedelta(seconds=CHECK_GRACE_SECONDS))
    puts = CheckerJob.objects.filter(flag__round=game_round, operation="put_flag").select_related("flag__checker_run")
    if len(puts) != game_round.flags.count():
        raise ValidationError("Неполный набор заданий установки.")
    checks = []
    for put in puts:
        # Copy the original binding even if the endpoint has since changed.
        for operation in ("get_flag", "check_service"):
            job = CheckerJob(flag_id=put.flag_id, endpoint_id=put.endpoint_id, operation=operation,
                             instance_id=put.instance_id, port=put.port, container_id=put.container_id,
                             deadline=deadline)
            if operation == "get_flag" and put.flag.checker_run.put_status != "OK":
                job.state, job.result, job.error_code, job.finished_at = "done", "ERROR", "put_failed", now
            checks.append(job)
    CheckerJob.objects.bulk_create(checks)
    game_round.state = "checking"
    game_round.save(update_fields=["state"])


def _finalize_ready(game_round, now):
    jobs = CheckerJob.objects.filter(flag__round=game_round)
    if jobs.exclude(state__in=TERMINAL).exists():
        return False
    flags = list(game_round.flags.select_related("checker_run").prefetch_related("jobs"))
    if jobs.count() != len(flags) * 3:
        raise ValidationError("Неполный набор заданий: требуется проверка организатора.")
    for flag in flags:
        results = {job.operation: job.result for job in flag.jobs.all()}
        run = flag.checker_run
        run.get_status, run.service_status, run.checked_at = results["get_flag"], results["check_service"], now
    CheckerRun.objects.bulk_update([flag.checker_run for flag in flags], ["get_status", "service_status", "checked_at"])
    from .game_services import finalize_scores
    finalize_scores(game_round, now)
    return True


def _maintenance(now):
    _expire_jobs(now)
    active = Round.objects.filter(checker_backend="http", competition__status="running").exclude(state="finished")
    due = list(active.filter(state="open", expires_at__lte=now))
    for game_round in due:
        begin_checks(game_round, now)
    if due:
        _expire_jobs(now)  # A worker resumed after the grace period must not send HTTP.
    for game_round in active.filter(state="checking"):
        _finalize_ready(game_round, now)


@serialized_mutation(durable=True)
def maintain_jobs():
    _maintenance(timezone.now())


@dataclass(frozen=True)
class Claim:
    job_id: uuid.UUID
    lease: uuid.UUID


@serialized_mutation(durable=True)
def claim_job():
    _maintenance(timezone.now())
    now = timezone.now()
    # The mutation lock covers this query and the lease write, including other workers.
    busy = CheckerJob.objects.filter(state="running", lease_until__gt=now).values("endpoint_id")
    available = CheckerJob.objects.filter(
        Q(state="pending") | Q(state="running", lease_until__lte=now),
        Q(operation="put_flag", flag__round__state="open")
        | Q(operation__in=("get_flag", "check_service"), flag__round__state="checking"),
        flag__round__competition__status="running", flag__round__competition__launch_state="idle",
        deadline__gt=now, attempts__lt=MAX_ATTEMPTS,
    ).exclude(endpoint_id__in=busy)
    job = available.order_by("deadline", "created_at", "pk").first()
    if job is None:
        return None
    job.attempts += 1
    job.state, job.lease = "running", uuid.uuid4()
    job.lease_until = min(now + timedelta(seconds=LEASE_SECONDS), job.deadline)
    job.started_at = now
    job.save(update_fields=["attempts", "state", "lease", "lease_until", "started_at"])
    return Claim(job.pk, job.lease)


@serialized_mutation(durable=True)
def record_result(claim, result):
    now = timezone.now()
    job = CheckerJob.objects.select_related("flag__round__competition", "endpoint", "flag__team_service").get(pk=claim.job_id)
    game_round = job.flag.round
    required = "open" if job.operation == "put_flag" else "checking"
    if (job.state != "running" or job.lease != claim.lease or job.lease_until <= now
            or job.deadline <= now or game_round.state != required
            or game_round.competition.status != "running" or game_round.competition.launch_state != "idle"):
        return False
    if not isinstance(result, HTTPResult) or result.status not in ("OK", "DOWN", "MUMBLE", "ERROR") or result.code not in SAFE_CODES:
        result = HTTPResult("ERROR", "checker")
    service, endpoint = job.flag.team_service, job.endpoint
    if (endpoint.team_service_id != service.pk or endpoint.instance_id != job.instance_id
            or endpoint.port != job.port or service.host_port != job.port
            or endpoint.container_id != job.container_id or service.container_id != job.container_id):
        result = HTTPResult("ERROR", "endpoint")
    if result.retryable and job.attempts < MAX_ATTEMPTS and now + timedelta(seconds=2) < job.deadline:
        job.state, job.lease, job.lease_until, job.error_code = "pending", None, None, result.code
        job.save(update_fields=["state", "lease", "lease_until", "error_code"])
    else:
        _terminal(job, result.status, result.code, now)
    if game_round.state == "checking":
        _finalize_ready(game_round, now)
    return True
