from contextlib import closing

import docker
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from requests.exceptions import RequestException
from django.core.management.base import BaseCommand, CommandError

from competitions.infrastructure import get_docker_client
from competitions.managed_instances import (
    extra_resources, identity, instances, registered_container, resource_state, verify_resource, verify_topology,
)
from competitions.models import Competition, TeamService


class Command(BaseCommand):
    help = "Inspect one managed tournament. Remove only its stopped resources with an explicit launch UUID."

    def add_arguments(self, parser):
        parser.add_argument("competition_id", type=int)
        parser.add_argument("--remove-stopped", metavar="LAUNCH_UUID")

    def handle(self, *args, **options):
        try:
            self.inspect(options)
        except Competition.DoesNotExist:
            raise CommandError("Automatic competition not found.") from None
        except (ObjectDoesNotExist, ValidationError, docker.errors.DockerException, RequestException, OSError):
            raise CommandError("Could not verify Docker resources. Review this launch before retrying.") from None

    def inspect(self, options):
        current = Competition.objects.get(pk=options["competition_id"], automatic=True)
        run = current.current_launch_attempt_id
        if not run:
            raise CommandError("No launch registered.")
        remove = options["remove_stopped"]
        if remove is not None and (remove != str(run) or current.status != "finished"
                                   or current.shutdown_state != "stopped"):
            raise CommandError("Requires a stopped, finished competition and its exact launch UUID.")
        self.stdout.write(f"Competition {current.pk}, launch {run}")
        with closing(get_docker_client()) as client:
            services = list(instances(current))
            extra = extra_resources(client, run, services)
            if not services or any(extra.values()):
                self.stdout.write(f"Manual review: {len(services)} registered, unexpected resources {extra}")
                if remove:
                    raise CommandError("Review resource ownership before removal.")
            for service in services:
                if remove is None:
                    state = resource_state(client, service)
                    self.stdout.write(f"Service {service.pk}, DB {service.status}, verification {state}")
                    continue
                name, labels = identity(service)
                try:
                    container = registered_container(client, service)
                except docker.errors.NotFound:
                    container = None
                state = container.status if container else "missing"
                self.stdout.write(f"{name} · DB {service.status} · Docker {state}")
                if container:
                    if state != "exited":
                        raise CommandError("Container still active.")
                    verify_topology(client, service, container)
                    container.remove()
                for collection in (client.networks, client.volumes):
                    try:
                        resource = collection.get(name)
                    except docker.errors.NotFound:
                        continue
                    verify_resource(resource, name, labels)
                    resource.remove()
                TeamService.objects.filter(pk=service.pk).update(status="removed")
            if remove:
                Competition.objects.filter(pk=current.pk).update(shutdown_state="removed")
