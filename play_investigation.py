"""Interactive acceptance run. The operator chooses answers from the rendered pages."""
import argparse
import hashlib
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from html import unescape
from pathlib import Path
from queue import Empty, Queue
from threading import Thread

from benchmark_checker import LAUNCHER, components, emit, require


def visit(browser, url):
    response = browser.get(url)
    require(response.status_code == 200, f"GET {url} returned {response.status_code}")
    return response.content


def post(browser, url, expected=302, **data):
    from django.conf import settings

    data["csrfmiddlewaretoken"] = browser.cookies[settings.CSRF_COOKIE_NAME].value
    response = browser.post(url, data)
    require(response.status_code == expected, f"POST {url} returned {response.status_code}")
    return response.content


def choose(page, length, expires):
    """Only show the public choices. Never read or compute a solution here."""
    from django.utils import timezone

    rows = re.findall(r'</th><td>(.*?)</td>\s*<td><ul class="ledger">(.*?)</ul>', page)
    require(len(rows) == length, "Unexpected task size")
    codes = []
    for prompt, options in rows:
        variants = re.findall(r'<li>(.*?) · <code>([0-9a-f]{4})</code>', options)
        require(len(variants) == 6, "Invalid choices")
        print(unescape(prompt), flush=True)
        for i, (option, _) in enumerate(variants, 1):
            print(f"  {i}. {unescape(option)}")
        codes.append([code for _, code in variants])
    print(f"Введите {length} номеров вариантов подряд (1–6), затем Enter.", flush=True)
    inbox = Queue()
    Thread(target=lambda: inbox.put(sys.stdin.readline().strip()), daemon=True).start()
    try:
        answer = inbox.get(timeout=max(0, (expires - timezone.now()).total_seconds()))
    except Empty:
        raise RuntimeError("Round deadline reached") from None
    require(len(answer) == length and all(c in "123456" for c in answer), "Invalid selection")
    return "CTF{" + "-".join(row[int(c) - 1] for row, c in zip(codes, answer)) + "}"


def play(game, current, browser, name, size):
    from django.urls import reverse
    from competitions.models import Capture

    html = visit(browser, reverse("game_detail", args=[game.pk])).decode()
    links = re.findall(r'<a href="([^"]+/game/cases/(\d+)/)">([^<]+)</a>', html)
    matches = [(path, pk) for path, pk, label in links if name in label]
    require(len(matches) == 1, "Missing target on the game screen")
    path, target = matches[0]
    page = visit(browser, path).decode()
    print(re.search(r"<h1>(.*?)</h1>", page)[1], re.search(r'</p>\s*<p>(.*?)</p>', page)[1], flush=True)
    solution = choose(page, size, current.expires_at)
    submit = reverse("game_submit_flag", args=[game.pk])
    for _ in range(2):
        post(browser, submit, flag=solution, target=target)
        require(Capture.objects.filter(flag_id=target, flag__round=current).count() == 1, "Solution not accepted once")
    require(browser.get(path).status_code == 404, "Solved target remained open")
    emit(round=current.number, solved=name, rows=size, duplicate_blocked=True)


def exercise_apps(game, clients):
    from django.urls import reverse
    from competitions.managed_instances import instances

    apps = {}
    for item in instances(game).select_related("participation__team"):
        name = item.participation.team.name
        path = reverse("team_app", args=[game.pk, item.pk])
        apps[name, item.service.runtime] = (item, path)
        visit(clients[name], path)
        peer = clients["North" if name == "South" else "South"]
        require(peer.get(path).status_code == 404, "Cross-team access")
        require(clients[name].get(path + "checker/health").status_code == 404, "Internal route exposed")

    north, south = clients["North"], clients["South"]
    memos = apps["South", "training_http"][1] + "memos/"
    catalog = apps["North", "catalog_http"][1]
    archive = apps["South", "release_http"][1]

    def memo(action, status=200, **fields):
        return post(south, memos + action, status, **fields)

    def key(body):
        match = re.search(rb"<code>([0-9a-f]{64})</code>", body)
        require(match, "Missing memo key")
        return match[1].decode()

    def check_reads():
        require(b"Atlas" in visit(north, catalog + "?q=atlas"), "Search failed")
        page = visit(north, catalog + "compare?name=Atlas&name=Pocket+compass&qty=2&qty=3")
        require("624 г".encode() in page, "Comparison failed")
        file = visit(south, archive + "downloads/field-guide.txt")
        require(file == b"Field guide, edition 1\n" and hashlib.sha256(file).hexdigest().encode()
                in visit(south, archive + "SHA256SUMS"), "Manifest mismatch")

    visit(south, memos.rstrip("/"))
    owner = key(memo("save", body="Sample note"))
    reader = key(memo("share", key=owner))
    require(b"Sample note" in memo("read", key=reader), "Reading failed")
    memo("revoke", key=owner)
    memo("read", 404, key=reader)
    reader = key(memo("share", key=owner))
    check_reads()
    for name, runtime in (("South", "training_http"), ("North", "catalog_http"), ("South", "release_http")):
        item, _ = apps[name, runtime]
        post(clients[name], reverse("game_apply_defense", args=[game.pk, item.pk]))
        require(item.checker_endpoint.defense_actions.filter(state="confirmed").exists(), "Defense failed")
    memo("read", 404, key=reader)
    memo("share", 403, key=owner)
    require(b"Sample note" in memo("read", key=owner), "Owner denied")
    check_reads()
    emit(own_apps=6, defenses=3, permissions="OK", catalog="OK", manifest="OK")


def run():
    from django.contrib.auth.models import Permission, User
    from django.test import Client
    from django.urls import reverse
    from competitions.docker_load import temporary_fleet
    from competitions.game_services import audit_scores
    from competitions.investigations import SCENARIOS
    from competitions.models import CheckerJob, Competition, Service, Team

    def session():
        return Client(HTTP_HOST="127.0.0.1", enforce_csrf_checks=True)

    host = session()
    organizer = User.objects.create(username="host", is_staff=True)
    organizer.user_permissions.add(*Permission.objects.filter(codename__in=["add_competition", "change_competition"]))
    host.force_login(organizer)
    create = reverse("competition_create")
    visit(host, create)
    post(host, create, name="Investigation Cup", description="Lab", automatic="on", round_count=2,
         round_seconds=150, play_mode="investigation", case_types=list(SCENARIOS),
         services=list(Service.objects.values_list("pk", flat=True)))
    game = Competition.objects.get()
    post(host, reverse("competition_transition", args=[game.pk, "register"]))
    players = {}
    for name in ("North", "South"):
        client = players[name] = session()
        visit(client, reverse("signup"))
        password = secrets.token_urlsafe(24)
        post(client, reverse("signup"), username=name, password1=password, password2=password)
        visit(client, reverse("team_create"))
        post(client, reverse("team_create"), name=name)
        detail = visit(client, reverse("competition_detail", args=[game.pk]))
        require("Кубок расследований".encode() in detail, "Missing rules")
        post(client, reverse("competition_register_team", args=[game.pk, Team.objects.get(name=name).pk]))

    def wait_for(predicate, seconds=100):
        end = time.monotonic() + seconds
        while not predicate():
            require(time.monotonic() < end and all(p.poll() is None for p in children), "Scheduler/worker timeout")
            time.sleep(.5)

    with temporary_fleet(game, 2, emit) as fleet:
        post(host, reverse("competition_transition", args=[game.pk, "start"]))
        fleet.ready()
        visit(host, reverse("organizer_overview", args=[game.pk]))
        with components(4) as children:
            for number in (1, 2):
                wait_for(lambda: game.rounds.filter(number=number, state="open").exists())
                current = game.rounds.get(number=number)
                wait_for(lambda: current.flags.filter(state="installed").count() == 6)
                if number == 1:
                    exercise_apps(game, players)
                    play(game, current, players["North"], "Notes", 5)
                    scores = [(1, "North", 10, 30, 3, 43), (2, "South", 0, 20, 3, 23)]
                else:
                    play(game, current, players["South"], "Catalog", 7)
                    play(game, current, players["North"], "Release Archive", 7)
                    scores = [(1, "North", 20, 50, 6, 76), (2, "South", 10, 40, 6, 56)]
                wait_for(lambda: game.rounds.filter(number=number, state="finished").exists(), 220)
                jobs = CheckerJob.objects.filter(flag__round=current)
                require(jobs.count() == jobs.filter(state="done", result="OK").count() == 18, "Checker results")
                require(audit_scores(game)["ok"], "Inconsistent journal")
                board = visit(session(), reverse("game_scoreboard", args=[game.pk])).decode()
                for rank, name, attack, defense, available, total in scores:
                    row = f"{rank} {name} {attack} {defense} {available} {total}"
                    require(row in " ".join(re.sub("<[^>]+>", " ", board).split()), "Scoreboard mismatch")
                    visit(players[name], reverse("game_detail", args=[game.pk]))
                emit(round=number, checker_ok=18, scoreboard=scores, audit="OK")
            wait_for(lambda: Competition.objects.filter(pk=game.pk, status="finished").exists())
            game.refresh_from_db()
            visit(host, reverse("organizer_report", args=[game.pk]))
            fleet.finish(organizer, children[1])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docker", action="store_true", required=True, help="Create and remove six disposable instances")
    parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="ctf-cup-") as directory:
        home = Path(directory).resolve() / "installation"
        os.environ.update(CTF_LOCAL_HOME=str(home), DJANGO_SETTINGS_MODULE="config.local_settings")
        subprocess.run([*LAUNCHER, "init"], check=True, timeout=90)
        import django
        from django.conf import settings
        from django.db import connections

        django.setup()
        require(settings.DATABASES["default"]["NAME"] == home / "platform.sqlite3", "Temporary database required")
        try:
            run()
        finally:
            connections.close_all()
