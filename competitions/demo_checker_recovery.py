"""Rehearse a lost worker response in demo.py's disposable HTTP tournament."""
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management import call_command

from .checker_http import HTTPResult
from .checker_jobs import Claim, record_result
from .checker_protocol import LOCAL_CONCURRENCY
from .demo_round import prepare_competition, verify
from .game_services import finish_round, open_round, scoreboard
from .models import CheckerJob, ScoreEvent


LOST_RESPONSE = 71


def abandon_successful_response():
    """Child process only. Stop after real HTTP and before the worker's DB write."""
    verify(settings.SETTINGS_MODULE == "config.demo_settings", "Disposable settings required")

    def exit_before_record(claim, result):
        verify(result.status == "OK", "Expected a successful HTTP response before interruption")
        os._exit(LOST_RESPONSE)

    with patch("competitions.checker_worker.record_result", exit_before_record):
        call_command("checker_worker", max_jobs=1)


def lose_worker(jobs):
    child = subprocess.run([
        sys.executable, "-c", "import django; django.setup(); "
        "from competitions.demo_checker_recovery import abandon_successful_response; abandon_successful_response()",
    ], cwd=settings.BASE_DIR, timeout=35, check=False)
    verify(child.returncode == LOST_RESPONSE, "Worker did not stop at the expected boundary")
    job = jobs.get(state="running")
    verify(job.attempts == 1 and not job.result, "Lost attempt unexpectedly recorded")
    return job


def process_jobs(count, *, watch=False):
    command = [sys.executable, "manage.py", "checker_worker", "--max-jobs", str(count),
               "--concurrency", str(LOCAL_CONCURRENCY)]
    if watch:
        command.append("--watch")
    subprocess.run(command, cwd=settings.BASE_DIR, timeout=45, check=True)


def recover(job, *, remaining_jobs=1):
    stale = Claim(job.pk, job.lease)
    process_jobs(remaining_jobs, watch=True)
    job.refresh_from_db()
    verify((job.state, job.result, job.attempts) == ("done", "OK", 2) and job.lease != stale.lease,
           "The replacement worker did not finish the original job on its second attempt")
    verify(not record_result(stale, HTTPResult("DOWN", "unreachable")), "Late result was accepted")


def stored_records(directory, job):
    path = directory / f"{job.instance_id}.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT COUNT(*) FROM notes WHERE id = ?", (job.flag_id,)).fetchone()[0]


def run_recovery_drill(launch, directory):
    competition, organizer = prepare_competition(launch, "Проверка восстановления worker.",
                                                 output=print, include_releases=True)
    game_round = open_round(competition, organizer, number=1, backend="http")
    jobs = CheckerJob.objects.filter(flag__round=game_round)
    put = lose_worker(jobs)
    verify(put.operation == "put_flag" and stored_records(directory, put) == 1,
           "The service did not commit the original PUT")
    # The lease stays on the interrupted job while other installations proceed.
    recover(put, remaining_jobs=6)
    verify(stored_records(directory, put) == 1 and game_round.flags.filter(state="installed").count() == 6,
           "Replayed installation did not preserve one record")
    print("PUT recovered: one service record, two attempts, stale response rejected.")

    finish_round(game_round, organizer)
    process_jobs(11)
    last = lose_worker(jobs)
    verify(last.operation in ("get_flag", "check_service") and jobs.filter(state="done").count() == 17,
           "Expected one outstanding final check")
    try:
        open_round(competition, organizer, number=2, backend="http")
    except ValidationError:
        verify(competition.rounds.count() == 1, "Unexpected next round")
    else:
        raise RuntimeError("Next round opened before recovery")
    verify(not ScoreEvent.objects.filter(flag__round=game_round).exists(), "Round scored prematurely")
    recover(last)
    process_jobs(1)  # Re-run maintenance on the finished round.
    game_round.refresh_from_db()
    verify(game_round.state == "finished" and jobs.count() == 18 and not jobs.exclude(state="done", result="OK").exists(),
           "Incomplete final journal")
    event_count = ScoreEvent.objects.filter(flag__round=game_round).count()
    verify(event_count == 12, "Unexpected score event count")
    call_command("audit_game_scores", competition.pk)
    for row in scoreboard(competition):
        verify((row["attack"], row["defense"], row["availability"], row["total"]) == (0, 30, 3, 33),
               "Unexpected team score after recovery")
        print(f'{row["team"].name}: defense={row["defense"]}, availability={row["availability"]}, total={row["total"]}')
    open_round(competition, organizer, number=2, backend="http")
    print("18 successful jobs, 12 score events. Round 2 opened only after the final check recovered.")
