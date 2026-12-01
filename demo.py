"""Run with the project venv: python demo.py browser | verify | http | docker."""
import argparse
import os
import secrets
import tempfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("verify", "http", "docker", "browser"))
    parser.add_argument("--docker", action="store_true", help="Prepare the browser demo using local Docker")
    parser.add_argument("--live", action="store_true", help="Keep a local HTTP round open for the browser demo")
    parser.add_argument("--no-open", action="store_true", help="Print the browser URL without opening a tab")
    args = parser.parse_args()
    mode = args.mode
    if mode != "browser" and (args.docker or args.no_open or args.live):
        parser.error("--docker, --live and --no-open apply only to browser mode")
    if args.live and args.docker:
        parser.error("--live uses local HTTP instances and cannot be combined with --docker")
    import django
    from django.core.management import call_command
    from django.db import connections

    with tempfile.TemporaryDirectory(prefix="ctf-demo-") as temporary:
        os.environ.update(DJANGO_SETTINGS_MODULE="config.demo_settings", CTF_DEMO_DIR=temporary,
                          DJANGO_SECRET_KEY=secrets.token_hex(48))
        django.setup()
        try:
            directory = Path(temporary).resolve()
            if connections["default"].settings_dict["NAME"] != directory / "demo.sqlite3":
                raise RuntimeError("Demo commands require this run's temporary SQLite database")
            if mode == "verify":
                os.environ["CTF_RUN_HTTP_INTEGRATION"] = "1"
                call_command("check")
                call_command("makemigrations", check=True, dry_run=True)
                call_command("test", interactive=False)
                return
            from competitions.demo_round import localhost_instances, play
            call_command("init_checker_key", str(directory / "checker.key"))
            call_command("migrate", interactive=False, verbosity=0)
            if args.live:
                from competitions.demo_browser import show_live
                from competitions.demo_round import start_live
                with localhost_instances(directory) as launch:
                    competition, organizer = start_live(launch)
                    show_live(competition, organizer, open_browser=not args.no_open)
                return
            if mode == "docker" or args.docker:
                import docker
                from competitions.demo_docker import docker_instances
                try:
                    with docker_instances() as launch:
                        competition = play(launch)
                except docker.errors.DockerException as error:
                    raise SystemExit(f"Local Docker operation failed ({type(error).__name__}). "
                                     "Check Docker Desktop and the reported demo-run.") from None
            else:
                with localhost_instances(directory) as launch:
                    competition = play(launch)
            if mode == "browser":
                from competitions.demo_browser import show_results
                show_results(competition, open_browser=not args.no_open)
        finally:
            connections.close_all()


if __name__ == "__main__":
    main()
