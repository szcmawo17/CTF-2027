"""Initialize and run an ordinary, persistent competition on this computer."""
import argparse
import http.client
import os
import signal
import subprocess
import sys
import time
import warnings
from contextlib import closing, contextmanager
from getpass import GetPassWarning, getpass
from pathlib import Path
from threading import Event, Thread

from competitions.checker_protocol import LOCAL_CONCURRENCY, MAX_CONCURRENCY
from config.local_storage import SetupError, check_private, directory, initialize, load_keys


ROOT = Path(__file__).resolve().parent
COMPONENTS = ("worker", "scheduler", "web")


@contextmanager
def operator_lock():
    # The OS releases this lock even when a previous launcher exited abruptly.
    with (directory() / "platform.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SetupError("This installation already has a launcher or its lock is unavailable.") from None
        yield


def check_schema(*, exact=False):
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    database = Path(connection.settings_dict["NAME"])
    if not database.is_file():
        raise SetupError("Database missing. Initialize a new installation or restore its backup.")
    check_private(database)
    executor = MigrationExecutor(connection)
    if exact and executor.loader.applied_migrations.keys() - executor.loader.disk_migrations.keys():
        raise SetupError("Unknown migrations. Use the application version matching the backup.")
    if executor.migration_plan(executor.loader.graph.leaf_nodes()):
        raise SetupError("Pending migrations. Back up the installation and migrate it before starting.")


def seed_catalog():
    from competitions.models import Service
    from competitions.mutation import mutation_transaction

    with mutation_transaction():
        for runtime, name in (("training_http", "Notes"), ("catalog_http", "Catalog"), ("release_http", "Release Archive")):
            if not Service.objects.filter(runtime=runtime).exists():
                Service.objects.create(name=name, runtime=runtime, description=name)


def create_organizer():
    from django.contrib.auth.forms import UserCreationForm
    from django.contrib.auth.models import Permission
    from django.db import transaction

    if not sys.stdin.isatty():
        raise SetupError("Use an interactive terminal to create the organizer.")
    form = UserCreationForm(data={"username": input("Organizer login: ").strip(),
        "password1": getpass("Password: "), "password2": getpass("Repeat password: ")})
    if not form.is_valid():
        raise SetupError("Check username availability, password strength and confirmation.")
    with transaction.atomic():
        user = form.save(commit=False)
        user.is_staff = True
        user.save()
        user.user_permissions.add(*Permission.objects.filter(content_type__app_label="competitions",
            codename__in=["add_competition", "change_competition"]))
    print("Organizer created.")


def check_registrations():
    from django.core.exceptions import ValidationError
    from competitions.checker_secrets import unseal
    from competitions.models import CheckerEndpoint, Service

    if set(Service.HTTP_RUNTIMES) - set(Service.objects.values_list("runtime", flat=True)):
        raise SetupError("Incomplete HTTP service catalog. Run init.")
    try:
        for endpoint in CheckerEndpoint.objects.iterator():
            unseal(endpoint.token_ciphertext, f"endpoint:{endpoint.instance_id}")
    except ValidationError:
        raise SetupError("Cannot verify registered instances. Restore the matching checker key and database.") from None


def preflight():
    from django.core.management import call_command
    from competitions.infrastructure import get_docker_client
    from competitions.training_infrastructure import RUNTIME_IMAGES

    check_schema()
    call_command("check")
    check_registrations()
    for role in COMPONENTS:
        log = directory() / f"{role}.log"
        if log.exists() or log.is_symlink():
            check_private(log)
    try:
        with closing(get_docker_client()) as client:
            version = client.version()
            if version["Os"] != "linux" or int(version["Version"].split(".")[0]) < 28 or not client.ping():
                raise SetupError("Linux containers and Docker Engine 28+ are required.")
            for tag in set(RUNTIME_IMAGES.values()):
                image = client.images.get(tag)
                config = image.attrs["Config"]
                if (config.get("User") != "10001:10001" or config.get("Entrypoint")
                        or config.get("Cmd") != ["python", "-m", "training_service.app"]):
                    raise SetupError("Unexpected training image configuration. Rebuild the local images.")
    except SetupError:
        raise
    except Exception:
        raise SetupError("Check the local Docker Engine and training image tags.") from None
    print("Ready: local keys, database, migrations, catalog, Docker and training images.", flush=True)


def listen_for_stop(stop):
    # A closed pipe also notifies children when the launcher disappears.
    try:
        if os.name == "nt":
            # A blocking ReadFile on inherited stdin can stall a spawned HTTP
            # child while Python initializes its standard handles. Peek only.
            import msvcrt
            import pywintypes
            import win32file
            import win32pipe
            handle = msvcrt.get_osfhandle(sys.stdin.fileno())
            if win32file.GetFileType(handle) == win32file.FILE_TYPE_PIPE:
                try:
                    while not stop.is_set():
                        if win32pipe.PeekNamedPipe(handle, 0)[1]:
                            return
                        stop.wait(.15)
                except pywintypes.error:
                    pass  # The launcher closed its end of the pipe.
                return
        os.read(sys.stdin.fileno(), 1)
    except OSError:
        pass
    finally:
        stop.set()


def web_ready(port):
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=1)) as client:
        try:
            client.request("GET", "/accounts/login/")
            response = client.getresponse()
            return response.status == 200 and b"csrfmiddlewaretoken" in response.read(64 * 1024)
        except (OSError, http.client.HTTPException):
            return False


def child(role, port, concurrency):
    from django.core.management import call_command

    stop = Event()
    Thread(target=listen_for_stop, args=(stop,), daemon=True).start()
    print("Started", role, flush=True)
    if role == "web":
        from django.contrib.staticfiles.handlers import StaticFilesHandler
        from django.core.wsgi import get_wsgi_application
        from waitress import create_server, wasyncore
        sockets = {}
        server = create_server(StaticFilesHandler(get_wsgi_application()), host="127.0.0.1",
                               port=port, map=sockets, threads=6, max_request_body_size=256 * 1024)
        try:
            while not stop.is_set():
                wasyncore.loop(timeout=.25, map=sockets, count=1)
        finally:
            server.close()
            server.task_dispatcher.shutdown(timeout=30)
            wasyncore.close_all(map=sockets)
    else:
        if role == "worker":
            from competitions.management.commands.checker_worker import Command
        else:
            from competitions.management.commands.run_scheduler import Command
        command = Command()
        command.stop_event = stop
        if role == "worker":
            print(f"Checker concurrency: {concurrency}", flush=True)
            call_command(command, watch=True, concurrency=concurrency)
        else:
            call_command(command)
    print("Stopped", role, flush=True)


def supervise(port, concurrency):
    from competitions.models import ProcessHeartbeat
    from django.utils import timezone

    children = {}
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    started = timezone.now()
    try:
        for role in COMPONENTS:
            with (directory() / f"{role}.log").open("ab") as log:
                children[role] = subprocess.Popen(
                    [sys.executable, "-u", str(Path(__file__).resolve()), "child", "--role", role, "--port", str(port),
                     "--checker-concurrency", str(concurrency)],
                    cwd=ROOT, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                    start_new_session=os.name != "nt",
                )
        Thread(target=listen_for_stop, args=(stop,), daemon=True).start()
        print(f"Starting web, worker (concurrency {concurrency}) and scheduler. Enter or Ctrl+C to stop.", flush=True)
        ready = False
        while not stop.wait(.5):
            for role, process in children.items():
                if process.poll() is not None:
                    raise SetupError(f"{role} exited. Check {role}.log.")
            if not ready:
                active = ProcessHeartbeat.objects.filter(name__in=["worker", "scheduler"], seen_at__gte=started)
                if active.count() == 2 and web_ready(port):
                    ready = True
                    print(f"Web http://127.0.0.1:{port}/ | worker and scheduler reporting", flush=True)
                elif (timezone.now() - started).total_seconds() > 45:
                    raise SetupError("Startup timed out. Check the component logs.")
    finally:
        for process in children.values():
            process.stdin.close()
        deadline = time.monotonic() + 90
        for process in children.values():
            try:
                process.wait(timeout=max(1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=10)
        print("Launcher stopped.", flush=True)
        if sys.exc_info()[0] is None:
            for role, process in children.items():
                if process.returncode:
                    raise SetupError(f"{role} exited abnormally. Check {role}.log.")


def interactive_terminal():
    if not sys.stdin.isatty():
        return False
    if os.name == "nt":
        # Windows reports NUL as a tty. Only a console can read a hidden passphrase.
        import pywintypes
        import win32console
        try:
            win32console.GetStdHandle(win32console.STD_INPUT_HANDLE).GetConsoleMode()
        except pywintypes.error:
            return False
    return True


def archive_password(*, confirm=False):
    if not interactive_terminal():
        raise SetupError("Use an interactive terminal for the backup passphrase.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        password = getpass("Backup passphrase: ")
        if confirm:
            if len(password.strip()) < 16:
                raise SetupError("Use a separate backup passphrase of at least 16 characters.")
            if password != getpass("Repeat backup passphrase: "):
                raise SetupError("Passphrases do not match.")
    return password


def inspect_snapshot(stage, *, preparing):
    """This CLI process initializes Django once, exclusively against the private copy."""
    os.environ["CTF_LOCAL_HOME"] = str(stage)
    import django
    django.setup()
    from django.contrib.sessions.models import Session
    from django.db import connection, connections, transaction
    from competitions.installation_audit import installation_report
    from competitions.models import ProcessHeartbeat

    try:
        if connection.settings_dict["NAME"] != stage / "platform.sqlite3":
            raise SetupError("Recovery requires an independent temporary database.")
        check_schema(exact=True)
        check_registrations()
        if preparing:
            with transaction.atomic():
                Session.objects.all().delete()
                ProcessHeartbeat.objects.all().delete()
        elif Session.objects.exists() or ProcessHeartbeat.objects.exists():
            raise SetupError("Unexpected session or process state in backup.")
        return installation_report()
    finally:
        connections.close_all()


def recovery_command(args):
    from config import local_backup as backup

    archive = None
    if args.archive:
        archive = backup.external_path(args.archive, new=args.action == "backup")
        if archive.suffix.lower() != ".ctfbak":
            raise SetupError("Use the .ctfbak extension for local backups.")
        if args.action != "backup" and not archive.is_file():
            raise SetupError("Backup file not found.")
    target = backup.external_path(args.target, new=True) if args.target else None
    if args.action == "backup" and archive.is_relative_to(directory()):
        raise SetupError("Store the backup outside the installation.")
    created = None
    with backup.staging_directory(target.parent if target else None) as stage:
        if args.action in ("audit", "backup"):
            load_keys()  # Never create a launcher lock in an uninitialized directory.
            with operator_lock():
                password = archive_password(confirm=True) if archive else None
                backup.snapshot(stage)
                report = inspect_snapshot(stage, preparing=True)
                if archive:
                    created = backup.write_archive(stage, archive, password, report)
        else:
            created, expected = backup.unpack_archive(stage, archive, archive_password())
            report = inspect_snapshot(stage, preparing=False)
            if report != expected:
                raise SetupError("The restored standings or history differ from the backup report.")
            if target:
                backup.publish_installation(stage, target)
    print(f"{args.action} OK" + (f" | snapshot {created}" if created else ""))
    print(" ".join(f"{key}={value}" for key, value in report.items()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "organizer", "check", "start", "child",
                                           "audit", "backup", "verify-backup", "restore"))
    parser.add_argument("archive", nargs="?", type=Path, help="Absolute .ctfbak path outside Git")
    parser.add_argument("--target", type=Path, help="New installation directory for restore")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--checker-concurrency", type=int, default=LOCAL_CONCURRENCY,
                        choices=range(1, MAX_CONCURRENCY + 1), help="Maximum simultaneous HTTP checks")
    parser.add_argument("--role", choices=COMPONENTS, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if (args.action in ("backup", "verify-backup", "restore")) != bool(args.archive):
        parser.error("Only backup, verify-backup and restore require an archive path.")
    if (args.action == "restore") != bool(args.target):
        parser.error("Only restore requires --target with a new directory.")
    if args.action == "child" and not args.role:
        parser.error("Missing component role.")
    if not 1024 <= args.port <= 65535:
        parser.error("Use a port between 1024 and 65535.")
    os.environ["DJANGO_SETTINGS_MODULE"] = "config.local_settings"
    if os.name != "nt":
        os.umask(0o077)
    if args.action in ("audit", "backup", "verify-backup", "restore"):
        recovery_command(args)
        return
    if args.action == "init":
        initialize()
    import django
    from django.core.management import call_command
    from django.db import connections
    django.setup()
    try:
        if args.action == "child" and args.role:
            try:
                child(args.role, args.port, args.checker_concurrency)
            except Exception as error:
                # Keep the failing operation, never exception messages, locals or payloads.
                cause = error.__context__ or error
                trace = cause.__traceback__
                while trace.tb_next is not None:
                    trace = trace.tb_next
                print(f"{args.role}: {type(cause).__name__} in {trace.tb_frame.f_code.co_name} "
                      f"at line {trace.tb_lineno}", file=sys.stderr, flush=True)
                raise
            return
        if args.action == "check":
            preflight()
            return
        with operator_lock():
            if args.action == "init":
                if (directory() / "platform.sqlite3").exists():
                    check_schema()
                else:
                    call_command("migrate", interactive=False, verbosity=0)
                seed_catalog()
                print("Local installation initialized. Catalog ready.")
            elif args.action == "organizer":
                check_schema()
                create_organizer()
            elif args.action == "start":
                preflight()
                supervise(args.port, args.checker_concurrency)
    finally:
        connections.close_all()


if __name__ == "__main__":
    try:
        main()
    except SetupError as error:
        raise SystemExit(str(error)) from None
    except Exception:
        raise SystemExit("Local operation failed. Check configuration, file permissions and component logs.") from None
