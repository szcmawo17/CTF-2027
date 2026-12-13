import signal
from threading import Event, current_thread, main_thread

from django.core.management.base import BaseCommand, CommandError
from competitions.checker_worker import run_one, serve_queue


class Command(BaseCommand):
    help = "Process queued jobs once, or wait for current and future tournaments with --watch."

    def add_arguments(self, parser):
        parser.add_argument("--max-jobs", type=int)
        parser.add_argument("--watch", action="store_true")
        parser.add_argument("--poll-seconds", type=int, default=1)

    def handle(self, *args, **options):
        limit = options["max_jobs"]
        if limit is not None and not 1 <= limit <= 1000:
            raise CommandError("max-jobs must be between 1 and 1000")
        if not 1 <= options["poll_seconds"] <= 60:
            raise CommandError("poll-seconds must be between 1 and 60")
        count = 0
        previous = {}
        try:
            if options["watch"]:
                stop = getattr(self, "stop_event", None) or Event()
                if current_thread() is main_thread():
                    for sig in (signal.SIGINT, signal.SIGTERM):
                        previous[sig] = signal.signal(sig, lambda *_: stop.set())
                count = serve_queue(stop, interval=options["poll_seconds"], limit=limit, report_progress=True)
            else:
                for _ in range(limit or 1):
                    if not run_one():
                        break
                    count += 1
        except Exception:
            raise CommandError("Worker stopped. Check job states; expired leases can be recovered. No raw error logged.") from None
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        self.stdout.write(f"Processed jobs: {count}")
