"""Instructor's two-team fixture, restricted to an empty disposable demo database."""
import http.client
import json
import secrets
import threading
import time
from contextlib import ExitStack, contextmanager

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.db import connection
from werkzeug.serving import WSGIRequestHandler, make_server

from training_service.app import create_app
from .checker_http import HTTPChecker, ProtocolFailure
from .checker_secrets import unseal
from .checkers import flag_digest
from .defense_services import apply_defense
from .game_services import finish_round, open_round, scoreboard
from .demo_browser import submit_instructor_sample
from .models import CheckerJob, Competition, DefenseAction, FlagMaterial, ScoreEvent, Service, TeamService
from .mutation import mutation_transaction
from .participation_services import register_team
from .services import create_team_services, finish_competition, open_registration, start_competition
from .team_services import create_team
from .training_infrastructure import _prepare, _record


def verify(condition, message):
    if not condition:
        raise RuntimeError(message)


@contextmanager
def localhost_instances(directory):
    class QuietHandler(WSGIRequestHandler):
        timeout = 5

        def log(self, *args, **kwargs):
            pass

    with ExitStack() as stack:
        def launch(service, endpoint, token):
            app = create_app(database=directory / f"{endpoint.instance_id}.sqlite3", token=token,
                             instance_id=endpoint.instance_id, runtime=service.service.runtime)
            server = make_server("127.0.0.1", 0, app, request_handler=QuietHandler)
            stack.callback(server.server_close)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(server.shutdown)
            return str(endpoint.instance_id), server.server_port
        yield launch


def public_response(port, path):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        client.request("GET", path)
        response = client.getresponse()
        return response.status, json.loads(response.read(4096))
    finally:
        client.close()


def verify_private_storage(instances):
    # Use the same synthetic record ID on every instance. A shared SQLite file
    # would reject the second, different value or return the wrong digest.
    probe_id = 2**62
    expiry = time.time() + 120
    probes = []
    for service in instances.select_related("checker_endpoint"):
        endpoint = service.checker_endpoint
        token = unseal(endpoint.token_ciphertext, f"endpoint:{endpoint.instance_id}")
        checker = HTTPChecker(endpoint.port, endpoint.instance_id, token, expiry)
        value = "CTF{" + secrets.token_hex(32) + "}"
        verify(checker.put_flag(service.pk, probe_id, value).value == "OK", "Storage probe refused")
        probes.append((checker, service.pk, flag_digest(value)))
    for checker, service_id, digest in probes:
        verify(checker.get_flag(service_id, probe_id, digest).value == "OK", "Instance storage mismatch")


def provision_demo_service(service, launch):
    """Provision one real HTTP instance with this disposable run's launcher."""
    endpoint = _prepare(service)
    token = unseal(endpoint.token_ciphertext, f"endpoint:{endpoint.instance_id}")
    identity, port = launch(service, endpoint, token)
    checker = HTTPChecker(port, endpoint.instance_id, token, None, service.service.runtime)
    deadline = time.monotonic() + 15
    while True:
        try:
            verify(checker.check_service(service.pk).value == "OK", "Initial public check failed")
            break
        except ProtocolFailure as exc:
            if exc.code not in ("unreachable", "transport", "timeout") or time.monotonic() >= deadline:
                raise RuntimeError("Training instance did not become ready") from None
            time.sleep(0.1)
    _record(service, endpoint, identity, port)


def prepare_competition(launch, description, *, output, include_releases=False):
    database = connection.settings_dict["NAME"]
    test_database = str(database).startswith("file:memorydb_") or database == ":memory:"
    if not test_database and database != settings.DEMO_DIR / "demo.sqlite3":
        raise RuntimeError("Disposable demo database required")
    verify(not Competition.objects.exists(), "A fresh demo database is required")
    users = get_user_model().objects
    organizer = users.create_user(username="instructor", is_staff=True)
    organizer.user_permissions.add(Permission.objects.get(content_type__app_label="competitions", codename="change_competition"))
    alice = users.create_user(username="red-captain")
    bob = users.create_user(username="blue-captain")
    service_types = [("Notes", "training_http"), ("Catalog", "catalog_http")]
    if include_releases:
        service_types.append(("Release Archive", "release_http"))
    name = "Notes, Catalog and Release Archive" if include_releases else "Notes and Catalog"
    competition = Competition.objects.create(name=name, description=description)
    for name, runtime in service_types:
        competition.services.add(Service.objects.create(name=name, runtime=runtime))
    open_registration(competition, organizer)
    register_team(competition, create_team("Red", alice), alice)
    register_team(competition, create_team("Blue", bob), bob)

    def provision(current):
        create_team_services(current)
        for service in TeamService.objects.filter(participation__competition=current).select_related("service"):
            provision_demo_service(service, launch)

    competition = start_competition(competition, organizer, deploy=provision)
    verify(competition.roster_frozen_at and competition.players.filter(role="captain").count() == 2,
           "Frozen roster mismatch")
    instances = TeamService.objects.filter(participation__competition=competition)
    expected = 2 * len(service_types)
    verify(instances.count() == expected == instances.values("host_port").distinct().count(), "Instance count mismatch")
    output(f"Registration closed. Two captains on the frozen roster, {expected} distinct localhost ports.")
    return competition, organizer


def install_round_data(game_round):
    count = game_round.flags.count()
    verify(count == 4, "Expected one flag per demo instance")
    call_command("checker_worker", max_jobs=count)
    verify(game_round.flags.filter(state="installed").count() == count and not FlagMaterial.objects.exists(),
           "Unconfirmed installation")
    return count


def start_live(launch, *, duration=900):
    competition, organizer = prepare_competition(launch, (
        "Живой HTTP-раунд команд Red и Blue. У каждой команды есть Notes и Catalog. "
        "Капитаны управляют защитой своих сервисов, организатор следит за проверками и результатами."
    ), output=print)
    game_round = open_round(competition, organizer, number=1, duration=duration, backend="http")
    install_round_data(game_round)
    return competition, organizer


def advance_schedule(competition, organizer, number, last_number, duration):
    """Return the number to wait for, or None once the scheduler yields control."""
    if not competition.rounds.filter(number=number, state="finished").exists():
        return number
    # Serialize the handoff with organizer actions between rounds.
    with mutation_transaction():
        current = Competition.objects.get(pk=competition.pk)
        if current.status != "running" or current.rounds.filter(number__gt=number).exists():
            return None
        if number == last_number:
            finish_competition(current, organizer)
            return None
        next_round = open_round(current, organizer, number=number + 1, duration=duration, backend="http")
        return next_round.number


def play(launch, *, output=print):
    competition, organizer = prepare_competition(launch, (
        "Демонстрационный HTTP-раунд Red и Blue. Для проверки начисления очков "
        "организатор передал Red один синтетический флаг Blue. "
        "В журнале каждой команды видны только её действия защиты и сдачи."
    ), output=output)
    red = competition.players.select_related("user").get(user__username="red-captain")
    blue = competition.players.select_related("user").get(user__username="blue-captain")
    alice, bob = red.user, blue.user
    submission_password = secrets.token_urlsafe(24)
    alice.set_password(submission_password)
    alice.save(update_fields=["password"])
    instances = TeamService.objects.filter(participation__competition=competition)
    for service in instances.filter(service__runtime="training_http"):
        apply_defense(competition.pk, service.pk, alice if service.participation_id == red.participation_id else bob)
    verify_private_storage(instances)
    output("Independent storage verified with one shared test ID and four distinct values.")
    game_round = open_round(competition, organizer, number=1, backend="http")
    target = game_round.flags.get(team_service__participation_id=blue.participation_id, team_service__service__runtime="catalog_http")
    # Instructor's single, synthetic scoring fixture, held only until submission.
    sample = unseal(target.material.ciphertext, f"flag:{target.pk}")
    count = install_round_data(game_round)
    submit_instructor_sample(competition, alice, submission_password, sample)
    output("Instructor's sample accepted for Red. Duplicate submission rejected.")
    del sample
    apply_defense(competition.pk, target.team_service_id, bob)
    for flag in game_round.flags.select_related("team_service__service"):
        service = flag.team_service
        if service.service.runtime == "training_http":
            verify(public_response(service.host_port, f"/notes/{flag.pk}")[0] == 404, "Private note visible")
            verify(public_response(service.host_port, "/notes/0") == (200, {"value": "Welcome to Notes"}), "Public note missing")
        else:
            verify(public_response(service.host_port, "/catalog?q=atlas") == (200, {"products": ["Atlas"]}), "Search failed")
    verify(ScoreEvent.objects.count() == 1 and DefenseAction.objects.filter(state="confirmed").count() == 3,
           "Unexpected events before finalization")
    output("Confirmed defenses: both Notes instances and Blue Catalog. Private notes hidden, public functions passed.")
    finish_round(game_round, organizer)
    call_command("checker_worker", max_jobs=2 * count)
    game_round.refresh_from_db()
    verify(game_round.state == "finished" and CheckerJob.objects.filter(flag__round=game_round, state="done",
           result="OK").count() == 3 * count, "Incomplete checker results")
    finish_competition(competition, organizer)
    call_command("audit_game_scores", competition.pk)
    for row in scoreboard(competition):
        owned = game_round.flags.filter(team_service__participation__team=row["team"])
        captures = row["team"].participations.get(competition=competition).captures.filter(flag__round=game_round).count()
        expected = (10 * captures, 10 * owned.filter(captures__isnull=True).count(), owned.count())
        verify((row["attack"], row["defense"], row["availability"]) == expected and row["total"] == sum(expected),
               "Team score mismatch")
        output(f"{row['team'].name}: attack={row['attack']}, defense={row['defense']}, "
               f"availability={row['availability']}, total={row['total']}")
    output(f"Verified {count} flags, {3 * count} HTTP jobs and {ScoreEvent.objects.count()} score events.")
    return competition
