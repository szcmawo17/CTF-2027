"""Run a disposable CTF tournament or verify the platform and its worker."""
import argparse
import json
import os
import secrets
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def demo_instances(directory, *, use_docker):
    if use_docker:
        import docker
        from competitions.demo_docker import DemoCleanupError, docker_instances
        try:
            with docker_instances(directory) as launch:
                yield launch
        except DemoCleanupError as error:
            raise SystemExit(str(error)) from None
        except docker.errors.DockerException as error:
            raise SystemExit(f"Local Docker operation failed ({type(error).__name__}). "
                             "Check Docker Desktop and the reported demo-run.") from None
    else:
        from competitions.demo_round import localhost_instances
        with localhost_instances(directory) as launch:
            yield launch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("verify", "verify-docker", "verify-recovery", "http", "docker", "browser", "docker-status"))
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--run-id", type=uuid.UUID, help="Limit docker-status to one demo UUID")
    source.add_argument("--demo-dir", type=Path, help="Compare Docker with a temporary demo database")
    parser.add_argument("--docker", action="store_true", help="Prepare the browser demo using local Docker")
    parser.add_argument("--live", action="store_true", help="Keep a local HTTP round open for the browser demo")
    parser.add_argument("--rounds", type=int, help="Automatically play this many live rounds, then finish")
    parser.add_argument("--round-seconds", type=int, help="Duration of each scheduled round (default: 900)")
    parser.add_argument("--no-open", action="store_true", help="Print the browser URL without opening a tab")
    args = parser.parse_args()
    mode = args.mode
    if mode != "browser" and (args.docker or args.no_open or args.live):
        parser.error("--docker, --live and --no-open apply only to browser mode")
    if args.rounds is not None and (not args.live or args.rounds < 1):
        parser.error("--rounds requires browser --live and a positive round count")
    if args.round_seconds is not None and (args.rounds is None or not 30 <= args.round_seconds <= 3600):
        parser.error("--round-seconds requires --rounds and a duration between 30 and 3600 seconds")
    if (args.run_id is not None or args.demo_dir is not None) and mode != "docker-status":
        parser.error("--run-id and --demo-dir apply only to docker-status")
    if mode == "docker-status":
        from competitions.demo_inventory import demo_registrations, local_demo_inventory
        try:
            run = args.run_id.hex if args.run_id is not None else None
            registrations = None
            if args.demo_dir is not None:
                run, registrations = demo_registrations(args.demo_dir)
            report = local_demo_inventory(run, registrations=registrations)
        except RuntimeError as error:
            parser.exit(1, f"{error}\n")
        print(json.dumps(report, indent=2, sort_keys=True))
        return
    duration = args.round_seconds or 900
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
            if mode == "verify-docker":
                os.environ["CTF_RUN_DOCKER_INTEGRATION"] = "1"
                call_command("test", "competitions.test_browser_demo.DockerBrowserTests",
                             "competitions.test_platform_local.LocalInstallationTests.test_managed_processes",
                             "competitions.test_automatic_docker",
                             "competitions.test_catalog_storefront.CatalogStorefrontTests.test_docker_catalog",
                             "competitions.test_deployment_inventory.DeploymentInventoryTests",
                             "competitions.test_tournament_management.TournamentWebFlowTests.test_site_tournament_with_docker",
                             interactive=False)
                return
            from competitions.demo_round import play, start_live
            call_command("init_checker_key", str(directory / "checker.key"))
            call_command("migrate", interactive=False, verbosity=0)
            with demo_instances(directory, use_docker=(mode == "docker" or args.docker)) as launch:
                if mode == "verify-recovery":
                    from competitions.demo_checker_recovery import run_recovery_drill
                    run_recovery_drill(launch, directory)
                    return
                if args.live:
                    from competitions.demo_browser import show_live
                    competition, organizer = start_live(launch, duration=duration)
                    show_live(competition, organizer, open_browser=not args.no_open,
                              rounds=args.rounds, duration=duration)
                    return
                competition = play(launch)
            if mode == "browser":
                from competitions.demo_browser import show_results
                show_results(competition, open_browser=not args.no_open)
        finally:
            connections.close_all()


if __name__ == "__main__":
    main()
