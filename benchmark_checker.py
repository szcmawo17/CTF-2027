"""Measure an automatic tournament on fresh local HTTP instances, without Docker."""
import argparse
import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event, Thread

from competitions.checker_metrics import percentile95
from competitions.checker_protocol import LOCAL_CONCURRENCY, MAX_CONCURRENCY


ROOT = Path(__file__).resolve().parent
LAUNCHER = [sys.executable, "-u", str(ROOT / "platform_local.py")]


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def emit(**values):
    print(json.dumps(values, sort_keys=True), flush=True)


def refresh_game(port, path, index, cookie, stop):
    """Like game-live.js, wait five seconds after receiving the previous page."""
    samples = []
    marker = f'kicker">Team {index} ·'.encode()
    stop.wait(index / 32)  # Spread the initial connections over at most one second.
    while not stop.is_set():
        start = time.monotonic()
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as client:
            client.request("GET", path, headers={"Cookie": cookie, "Connection": "close"})
            response = client.getresponse()
            body = response.read(256 * 1024)
            require(response.status == 200 and b'id="game-live"' in body and marker in body,
                    "Invalid game page or another team's session")
        samples.append(round((time.monotonic() - start) * 1000))
        stop.wait(5)
    return samples


@contextmanager
def live_players(game, cookies):
    """Serve only this disposable installation on a port allocated by the OS."""
    if not cookies:
        yield []
        return
    from django.core.wsgi import get_wsgi_application
    from django.urls import reverse
    from waitress import create_server, wasyncore

    path = reverse("game_detail", args=[game.pk])
    sockets = {}
    server = create_server(get_wsgi_application(), host="127.0.0.1", port=0, map=sockets,
                           threads=6, max_request_body_size=256 * 1024)
    stop = Event()
    closing_server = Event()

    def serve():
        while not closing_server.is_set():
            wasyncore.loop(timeout=.2, map=sockets, count=1)

    thread = Thread(target=serve, daemon=True)
    thread.start()
    try:
        with ThreadPoolExecutor(max_workers=len(cookies)) as clients:
            try:
                reads = [clients.submit(refresh_game, server.effective_port, path, index, cookie, stop)
                         for index, cookie in enumerate(cookies)]
                yield reads
            finally:
                stop.set()
        per_player = [task.result() for task in reads]
        require(all(per_player), "A player did not load the game")
        times = [ms for samples in per_player for ms in samples]
        emit(sessions=len(cookies), game_requests=len(times), game_p95_ms=percentile95(times),
             game_max_ms=max(times), min_requests_per_session=min(map(len, per_player)))
    finally:
        closing_server.set()
        thread.join()
        server.close()
        server.task_dispatcher.shutdown(timeout=30)
        wasyncore.close_all(map=sockets)


@contextmanager
def components(concurrency):
    """Use the ordinary process entry points with a disposable DB and stop pipes."""
    children = []
    try:
        for role in ("worker", "scheduler"):
            children.append(subprocess.Popen(
                [*LAUNCHER, "child", "--role", role, "--checker-concurrency", str(concurrency)],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, cwd=ROOT,
            ))
        yield children
    finally:
        for child in children:
            child.stdin.close()
        for child in children:
            try:
                child.wait(timeout=30)
            except subprocess.TimeoutExpired:
                child.terminate()
                child.wait(timeout=10)
    require(all(child.returncode == 0 for child in children), "Component shutdown failed")


def record_round(current, teams, concurrency):
    from competitions.checker_metrics import queue_metrics
    from competitions.models import CheckerJob

    jobs = CheckerJob.objects.filter(flag__round=current)
    stats = queue_metrics(jobs)
    results = Counter(jobs.values_list("result", flat=True))
    puts = jobs.filter(operation="put_flag").order_by("-finished_at")
    installed = puts.first()
    install_ms = (round((installed.finished_at - current.started_at).total_seconds() * 1000)
                  if installed and installed.finished_at else None)
    close_ms = round((current.finished_at - current.expires_at).total_seconds() * 1000)
    emit(round=current.number, install_ms=install_ms, close_ms=close_ms, results=results, **stats)
    require(results == {"OK": teams * 9}, "Incomplete or failed checks")
    require(stats["install"]["jobs"] == teams * 3 and stats["checks"]["jobs"] == teams * 6,
            "Incorrect phase sizes")
    for group in stats.values():
        require(group["done"] == group["jobs"] and group["min_margin_ms"] >= 0, "Missed a job deadline")
        require(group["peak"] <= concurrency, "More simultaneous attempts than requested")


def run_series(args, directory, launch):
    from django.conf import settings
    from django.contrib.auth.models import Permission, User
    from django.test import Client
    from django.urls import reverse

    from competitions.demo_round import provision_demo_service
    from competitions.game_services import audit_scores, scoreboard
    from competitions.models import Competition, FlagMaterial, ScoreEvent, Service, TeamService
    from competitions.participation_services import register_team
    from competitions.services import create_team_services, open_registration, start_competition
    from competitions.team_services import create_team

    require(settings.LOCAL_HOME == directory and not Competition.objects.exists(), "Fresh installation required")
    host = User.objects.create_user(username="organizer", is_staff=True)
    host.user_permissions.add(Permission.objects.get(codename="change_competition"))
    game = Competition.objects.create(name="Local load drill", automatic=True, round_count=args.rounds,
                                      round_seconds=args.round_seconds, stop_after_finish=False)
    game.services.set(Service.objects.all())
    open_registration(game, host)
    cookies = []
    for index in range(args.teams):
        captain = User.objects.create_user(username=f"user-{index}")
        register_team(game, create_team(f"Team {index}", captain), captain)
        if args.players:
            client = Client()
            client.force_login(captain)
            cookies.append(client.cookies[settings.SESSION_COOKIE_NAME].OutputString(attrs=[]))

    def deploy(current):
        create_team_services(current)
        for instance in TeamService.objects.select_related("service"):
            provision_demo_service(instance, launch)

    game = start_competition(game, host, deploy=deploy)
    require(TeamService.objects.values("host_port").distinct().count() == 3 * args.teams, "Port mismatch")
    emit(teams=args.teams, instances=3 * args.teams, concurrency=args.concurrency,
         rounds=args.rounds, round_seconds=args.round_seconds)
    viewer = Client(HTTP_HOST="127.0.0.1")
    url = reverse("game_scoreboard", args=[game.pk])
    with components(args.concurrency) as children, live_players(game, cookies) as reads:
        deadline = time.monotonic() + args.rounds * (args.round_seconds + 80)
        while True:
            for task in reads:
                if task.done():
                    task.result()
                    raise RuntimeError("Player exited early")
            for role, child in zip(("worker", "scheduler"), children):
                require(child.poll() is None, f"{role} exited with code {child.returncode}")
            require(time.monotonic() < deadline, "Tournament did not finish in time")
            game.refresh_from_db()
            if game.status == "finished":
                break
            time.sleep(.25)
        shutdown = time.monotonic()

    stop_ms = round((time.monotonic() - shutdown) * 1000)
    require(game.rounds.filter(state="finished").count() == args.rounds, "Incomplete rounds")
    for current in game.rounds.order_by("number"):
        record_round(current, args.teams, args.concurrency)
    require(audit_scores(game)["ok"] and not FlagMaterial.objects.exists(), "Score or material mismatch")
    scores = scoreboard(game)
    expected = args.rounds * 33
    require(len(scores) == args.teams and all(row["total"] == expected for row in scores), "Incorrect scores")
    page = viewer.get(url)
    require(page.status_code == 200 and page.content.count(f'class="total">{expected}</td>'.encode()) == args.teams,
            "Public standings mismatch")
    require(ScoreEvent.objects.count() == 6 * args.rounds * args.teams, "Unexpected number of score events")
    emit(audit="OK", score_per_team=expected, events=ScoreEvent.objects.count(), stop_ms=stop_ms)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--teams", type=int, default=8)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--round-seconds", type=int, default=30)
    parser.add_argument("--players", action="store_true", help="Refresh one authenticated game page per team via Waitress.")
    parser.add_argument("--concurrency", type=int, default=LOCAL_CONCURRENCY, choices=range(1, MAX_CONCURRENCY + 1))
    args = parser.parse_args()
    if not (2 <= args.teams <= 32 and 1 <= args.rounds <= 10 and 30 <= args.round_seconds <= 300):
        parser.error("Use 2–32 teams, 1–10 rounds, 30–300 seconds.")
    with tempfile.TemporaryDirectory(prefix="ctf-load-") as temp:
        directory = Path(temp).resolve() / "installation"
        os.environ.update(DJANGO_SETTINGS_MODULE="config.local_settings", CTF_LOCAL_HOME=str(directory))
        subprocess.run([*LAUNCHER, "init"], check=True, stdout=subprocess.DEVNULL, timeout=60, cwd=ROOT)
        import django
        django.setup()
        from django.db import connections
        from competitions.demo_round import localhost_instances
        try:
            with localhost_instances(directory) as launch:
                run_series(args, directory, launch)
        finally:
            connections.close_all()
    emit(cleanup="OK")


if __name__ == "__main__":
    main()
