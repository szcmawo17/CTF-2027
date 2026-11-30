"""Run with the project venv: python demo.py verify | http | docker."""
import argparse
import os
import secrets
import tempfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("verify", "http", "docker"))
    mode = parser.parse_args().mode
    import django
    from django.core.management import call_command
    from django.db import connections

    with tempfile.TemporaryDirectory(prefix="ctf-demo-") as temporary:
        os.environ.update(DJANGO_SETTINGS_MODULE="config.demo_settings", CTF_DEMO_DIR=temporary,
                          DJANGO_SECRET_KEY=secrets.token_hex(48))
        django.setup()
        try:
            if mode == "verify":
                os.environ["CTF_RUN_HTTP_INTEGRATION"] = "1"
                call_command("check")
                call_command("makemigrations", check=True, dry_run=True)
                call_command("test", interactive=False)
                return
            from competitions.demo_round import localhost_instances, play
            directory = Path(temporary)
            call_command("init_checker_key", str(directory / "checker.key"))
            call_command("migrate", interactive=False, verbosity=0)
            if mode == "docker":
                import docker
                from competitions.demo_docker import docker_instances
                try:
                    with docker_instances() as launch:
                        play(launch)
                except docker.errors.DockerException as error:
                    raise SystemExit(f"Local Docker operation failed ({type(error).__name__}). "
                                     "Check Docker Desktop and the reported demo-run.") from None
            else:
                with localhost_instances(directory) as launch:
                    play(launch)
        finally:
            connections.close_all()


if __name__ == "__main__":
    main()
