import signal
from threading import Event, current_thread, main_thread

from django.core.management.base import BaseCommand, CommandError
from django.db import OperationalError, close_old_connections

from competitions.scheduler import tick
from competitions.models import Competition


class Command(BaseCommand):
    help = "Advance automatic competitions and stop their instances after final scoring."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--competition", type=int, help="Follow one started series until it finishes.")

    def handle(self, *args, **options):
        stop = getattr(self, "stop_event", None) or Event()
        previous = {}
        selected = options["competition"]
        if selected is not None:
            games = Competition.objects.filter(pk=selected, automatic=True, status__in=["running", "finished"])
            if not games.exists():
                raise CommandError("Expected a started automatic competition.")
        try:
            if not options["once"] and current_thread() is main_thread():
                for sig in (signal.SIGINT, signal.SIGTERM):
                    previous[sig] = signal.signal(sig, lambda *_: stop.set())
            while not stop.is_set():
                close_old_connections()
                try:
                    tick(selected)
                    if selected is not None and games.filter(status="finished").exclude(shutdown_state="pending").exists():
                        return
                except OperationalError as error:
                    if options["once"] or (getattr(error.__cause__, "sqlite_errorcode", 0) & 255) not in (5, 6):
                        raise
                if options["once"]:
                    return
                stop.wait(2)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
