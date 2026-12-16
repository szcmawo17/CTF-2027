"""Read-only acceptance checks for a closed local tournament installation."""
import hashlib
import json

from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import F

from config.local_storage import SetupError
from .checker_jobs import TERMINAL
from .game_services import audit_scores
from .models import (
    Capture, CheckerEndpoint, CheckerJob, CheckerRun, Competition, CompetitionLaunchAttempt,
    DefenseAction, Flag, FlagMaterial, Round, ScoreEvent, TeamService,
)
from .standings import ranked_scoreboard


def require_idle():
    if (Competition.objects.exclude(status__in=("draft", "registration", "finished")).exists()
            or Competition.objects.exclude(launch_state="idle").exists()
            or CompetitionLaunchAttempt.objects.filter(state__in=("in_progress", "review")).exists()
            or Round.objects.exclude(state="finished", competition__status="finished").exists()
            or CheckerJob.objects.exclude(state__in=TERMINAL).exists()
            or FlagMaterial.objects.exists() or DefenseAction.objects.filter(state="pending").exists()):
        raise SetupError("Finish tournaments and resolve pending launches, defenses and checker jobs first.")
    if (Competition.objects.filter(shutdown_state__in=("pending", "review")).exists()
            or Competition.objects.filter(automatic=True, status="finished")
            .exclude(shutdown_state__in=("stopped", "removed")).exists()
            or TeamService.objects.exclude(status__in=("stopped", "removed", "exited"))
            .exclude(status="created", container_id="").exists()):
        raise SetupError("Stop tournament instances and confirm their state before backup.")


def check_rounds(game):
    """Check coverage as well as result codes. A lost flag can also lose all its events."""
    teams = list(game.participations.filter(is_active=True).values_list("pk", flat=True))
    services = list(game.services.values_list("pk", flat=True))
    expected = {(team, service) for team in teams for service in services}
    rounds = game.rounds.order_by("number").prefetch_related("flags__team_service")
    for number, current in enumerate(rounds.iterator(chunk_size=32), 1):
        actual = {(flag.team_service.participation_id, flag.team_service.service_id) for flag in current.flags.all()}
        if not expected or actual != expected or number != current.number:
            raise SetupError("Incomplete round history. Check services, flags and round numbers.")


def check_jobs():
    flags = Flag.objects.select_related("checker_run", "round").prefetch_related("jobs")
    for flag in flags.iterator(chunk_size=256):
        run = getattr(flag, "checker_run", None)
        if (not run or not run.checked_at or not run.put_status
                or flag.state != ("installed" if run.put_status == "OK" else "rejected")):
            raise SetupError("Incomplete checker result for a finished round.")
        expected = {}
        if flag.round.checker_backend == "http":
            expected = {"put_flag": run.put_status, "get_flag": run.get_status, "check_service": run.service_status}
        jobs = list(flag.jobs.all())
        if (len(jobs) != len(expected) or {job.operation: job.result for job in jobs} != expected
                or len({(job.endpoint_id, job.instance_id, job.container_id, job.port) for job in jobs}) > 1):
            raise SetupError("Checker jobs disagree with the recorded round results.")
    if CheckerJob.objects.exclude(endpoint__team_service_id=F("flag__team_service_id")).exists():
        raise SetupError("A checker job belongs to a different team service.")


def history_digest():
    """Include diagnostics and attempts even when they did not affect the standings."""
    digest = hashlib.sha256()
    fields = {
        Round: ("competition_id", "number", "started_at", "finished_at", "checker_backend"),
        Competition: ("play_mode", "case_types"),
        Flag: ("round_id", "team_service_id", "state", "case_type", "reinforced"),
        CheckerRun: ("flag_id", "put_status", "get_status", "service_status", "checked_at"),
        CheckerJob: ("flag_id", "endpoint_id", "instance_id", "operation", "state", "attempts",
                     "result", "error_code", "created_at", "started_at", "finished_at"),
        Capture: ("flag_id", "attacker_id", "submitted_by_id", "created_at"),
        DefenseAction: ("endpoint_id", "captain_id", "instance_id", "state", "requested_at", "finished_at"),
        ScoreEvent: ("flag_id", "participation_id", "capture_id", "kind", "points", "created_at"),
    }
    for model, names in fields.items():
        digest.update(model._meta.label.encode())
        for row in model.objects.order_by("pk").values_list("pk", *names).iterator():
            digest.update(json.dumps(row, default=str, separators=(",", ":")).encode())
    return digest.hexdigest()


def installation_report():
    """Only totals and a fingerprint leave the audit. Never print tokens or team data."""
    with connection.cursor() as cursor:
        if cursor.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise SetupError("SQLite integrity check failed.")
        if cursor.execute("PRAGMA foreign_key_check").fetchone():
            raise SetupError("SQLite foreign key check failed.")
    require_idle()
    check_jobs()
    for capture in Capture.objects.select_related("flag__round", "flag__team_service", "attacker", "submitted_by").iterator():
        try:
            capture.clean()
        except ValidationError:
            raise SetupError("Capture does not match the recorded player or competition.") from None
    digest = hashlib.sha256()
    completed = Competition.objects.filter(status="finished").order_by("pk")
    for game in completed:
        check_rounds(game)
        if not audit_scores(game)["ok"]:
            raise SetupError("Score events disagree with captures and checker results.")
        scores = [
            [row["team"].pk, row["team"].name, row["rank"], row["attack"], row["defense"],
             row["availability"], row["total"]] for row in ranked_scoreboard(game)
        ]
        digest.update(json.dumps([game.pk, scores], separators=(",", ":")).encode())
    return {
        "finished": completed.count(), "rounds": Round.objects.count(), "endpoints": CheckerEndpoint.objects.count(),
        "jobs": CheckerJob.objects.count(), "captures": Capture.objects.count(), "events": ScoreEvent.objects.count(),
        "standings_sha256": digest.hexdigest(), "history_sha256": history_digest(),
    }
