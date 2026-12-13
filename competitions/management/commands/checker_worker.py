import signal
from threading import Event, current_thread, main_thread

from django.core.management.base import BaseCommand, CommandError
from competitions.checker_protocol import MAX_CONCURRENCY
from competitions.checker_worker import serve_queue


class Command(BaseCommand):
    help = "Process queued jobs once, or wait for current and future tournaments with --watch."

    def add_arguments(self, parser):
        parser.add_argument("--max-jobs", type=int)
        parser.add_argument("--watch", action="store_true")
        parser.add_argument("--poll-seconds", type=int, default=1)
        parser.add_argument("--concurrency", type=int, default=1,
                            help=f"Concurrent HTTP checks, 1 to {MAX_CONCURRENCY} (default 1).")

    def handle(self, *args, **options):
        limit = options["max_jobs"]
        if limit is not None and not 1 <= limit <= 1000:
            raise CommandError("max-jobs must be between 1 and 1000")
        if not 1 <= options["poll_seconds"] <= 60:
            raise CommandError("poll-seconds must be between 1 and 60")
        if not 1 <= options["concurrency"] <= MAX_CONCURRENCY:
            raise CommandError(f"concurrency must be between 1 and {MAX_CONCURRENCY}")
        watch = options["watch"]
        stop = getattr(self, "stop_event", None) or Event()
        previous = {}
        try:
            if current_thread() is main_thread():
                for sig in (signal.SIGINT, signal.SIGTERM):
                    previous[sig] = signal.signal(sig, lambda *_: stop.set())
            count = serve_queue(stop, interval=options["poll_seconds"], limit=limit if watch else (limit or 1),
                                report_progress=watch, concurrency=options["concurrency"], watch=watch)
        except Exception:
            raise CommandError("Worker stopped. Check job states; expired leases can be recovered. No raw error logged.") from None
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        self.stdout.write(f"Processed jobs: {count}")
