import json
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from docker.errors import DockerException

from .demo_inventory import RUN_FILE, RUN_LABEL, demo_inventory, demo_registrations, local_demo_inventory


class InventoryTests(SimpleTestCase):
    def setUp(self):
        self.api = Mock(spec=["containers", "volumes", "networks", "images", "close"])
        self.api.containers.return_value = []
        self.api.volumes.return_value = {"Volumes": None, "Warnings": []}
        self.api.networks.return_value = []
        self.api.images.return_value = []

    def test_group_live_and_partial_runs_without_exposing_other_metadata(self):
        first, second = "a" * 32, "b" * 32
        self.api.containers.return_value = [
            {"Labels": {RUN_LABEL: first}, "State": state, "Command": "private"}
            for state in ("running", "exited")
        ] + [{"Labels": None}, {"Labels": {RUN_LABEL: "private"}}]
        self.api.volumes.return_value = {"Volumes": [{"Labels": {RUN_LABEL: second}, "Mountpoint": "private"}]}
        self.api.networks.return_value = [{"Labels": {RUN_LABEL: first}}]
        self.api.images.return_value = [{"Labels": {RUN_LABEL: first}}]
        report = demo_inventory(self.api)
        self.assertEqual(report["runs"], {
            first: {"containers": 2, "running_containers": 1, "volumes": 0, "networks": 1, "images": 1},
            second: {"containers": 0, "running_containers": 0, "volumes": 1, "networks": 0, "images": 0},
        })
        self.assertEqual(report["invalid_run_labels"], 1)
        self.assertNotIn("private", json.dumps(report))
        self.api.containers.assert_called_once_with(all=True, filters={"label": RUN_LABEL})

    def test_filter_every_resource_kind_by_exact_uuid(self):
        run = "a" * 32
        self.api.images.return_value = [{"Labels": {RUN_LABEL: "b" * 32}}]
        self.assertEqual(demo_inventory(self.api, run), {"runs": {}, "invalid_run_labels": 0})
        selector = {"label": f"{RUN_LABEL}={run}"}
        self.api.containers.assert_called_once_with(all=True, filters=selector)
        for listing in (self.api.images, self.api.networks, self.api.volumes):
            listing.assert_called_once_with(filters=selector)

    def test_incomplete_listing_is_an_error(self):
        self.api.volumes.return_value = {"Volumes": [], "Warnings": ["private"]}
        with self.assertRaisesRegex(RuntimeError, "^Docker reported an incomplete volume listing"):
            demo_inventory(self.api)

    def test_compare_registration_with_the_same_container_and_service_label(self):
        run = "a" * 32
        self.api.containers.return_value = [
            {"Id": key, "State": "exited", "Labels": {RUN_LABEL: label, "ctf.team_service_id": service}}
            for key, label, service in [
                ("expected", run, "1"), ("foreign", "b" * 32, "2"), ("different", run, "8"), ("extra", run, "4"),
            ]
        ]
        report = demo_inventory(self.api, run, registrations=[(1, "expected"), (2, "foreign"), (3, "different"), (4, "")])
        self.assertEqual(report["services"], {
            "matched": [1], "missing": [2], "unassigned": [4], "label_mismatch": [3], "unrecorded_containers": 1,
        })
        self.assertEqual(report["runs"][run]["running_containers"], 0)
        self.assertNotIn("foreign", json.dumps(report))

    def test_deployment_requires_run_label_and_exact_instance_name(self):
        run = "a" * 32
        name = f"ctf-demo-{run}-2"
        labels = {RUN_LABEL: run}
        self.api.networks.return_value = [{"Name": name, "Labels": labels}, {"Name": name, "Labels": labels},
                                          {"Name": name, "Labels": {RUN_LABEL: "b" * 32}}]
        self.api.volumes.return_value = {"Volumes": [{"Name": name, "Labels": labels},
                                                     {"Name": name + "0", "Labels": labels}]}
        self.api.containers.return_value = [
            {"Id": service, "State": "created", "Names": [f"/{name}"], "Labels": {**labels, "ctf.team_service_id": service}}
            for service in ("2", "1")
        ]
        report = demo_inventory(self.api, run, registrations=[(1, ""), (2, "")])
        self.assertEqual(report["deployment"], {
            "instances": [{"team_service_id": 1, "networks": 0, "volumes": 0, "containers": 0},
                          {"team_service_id": 2, "networks": 2, "volumes": 1, "containers": 1}],
            "unattributed": {"networks": 0, "volumes": 1, "containers": 1},
        })
        self.assertEqual(report["services"]["unrecorded_containers"], 2)

    def test_missing_database_is_not_created_and_malformed_marker_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            marker = folder / RUN_FILE
            marker.write_bytes(b"a" * 32 + b"\n")
            with self.assertRaisesRegex(RuntimeError, "Cannot read"):
                demo_registrations(folder)
            self.assertFalse((folder / "demo.sqlite3").exists())
            marker.write_bytes(b"a" * 32 + b"\nextra")
            with self.assertRaisesRegex(RuntimeError, "Invalid Docker demo run marker"):
                demo_registrations(folder)

    def test_engine_failure_closes_client_without_printing_partial_results(self):
        self.api.networks.side_effect = DockerException("private")
        with patch("competitions.demo_inventory.docker.APIClient", return_value=self.api):
            with self.assertRaisesRegex(RuntimeError, r"^Local Docker inventory failed \(DockerException\)\. Check Docker Desktop\.$"):
                local_demo_inventory(None)
        self.api.close.assert_called_once_with()
