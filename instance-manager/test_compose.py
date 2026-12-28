import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from uuid import uuid4
from unittest.mock import MagicMock, patch

import docker


spec = importlib.util.spec_from_file_location("backend", Path(__file__).with_name("docker-backend.py"))
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)


@unittest.skipUnless(os.getenv("COMPOSE_INTEGRATION_TEST") == "1", "Requires a test Docker daemon and python:3.13-slim")
class ComposeIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        backend.problems_root = Path(self.directory.name)
        backend.state_root = backend.problems_root / "state"
        backend.container_name_prefix = f"bbctf-test-{uuid4().hex[:10]}"
        backend.client = docker.from_env()
        backend.avaliable_ports[:] = range(backend.port_start, backend.port_end)
        self.ports = set(backend.avaliable_ports)
        self.document = {
            "name": "compose-test",
            "services": {
                "edge": self.service(["edge", "dmz"], {"FLAG1": "${FLAG1}", "SETTING": "kept", "LITERAL": "$$VALUE"}),
                "jump": self.service(["dmz", "core"], {"FLAG2": "${FLAG2}"}),
                "core": self.service(["core"], {"FLAG3": "${FLAG3}"}),
            },
            "networks": {"edge": {}, "dmz": {"internal": True}, "core": {"internal": True}},
            "volumes": {"data": {"name": "fixed-data"}},
        }
        self.document["services"]["edge"]["ports"] = [{"target": 80, "published": "8080", "host_ip": "127.0.0.1"}]
        self.document["services"]["core"]["volumes"] = ["data:/data"]
        self.config = {"compose_file": "compose.json"}

    def service(self, networks, environment):
        return {
            "image": "python:3.13-slim", "container_name": f"fixed-{networks[0]}",
            "command": ["python3", "-m", "http.server", "80"],
            "networks": networks, "environment": environment,
            "healthcheck": {
                "test": ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1/')"],
                "interval": "1s", "timeout": "3s", "retries": 10,
            },
        }

    def launch(self, uid):
        (backend.problems_root / "compose.json").write_text(json.dumps(self.document))
        self.addCleanup(backend.destroy_instance, 1, uid)
        return backend.start_container(self.config, 1, uid, {f"FLAG{i}": f"flag{{u{uid}-{i}}}" for i in range(1, 4)})

    def containers(self, uid):
        return {
            c.labels["com.docker.compose.service"]: c
            for c in backend.client.containers.list(all=True, filters={"label": f"{backend.instance_label}={backend.instance_name(1, uid)}"})
        }

    def execute(self, container, script):
        result = container.exec_run(["python3", "-c", script])
        self.assertEqual(result.exit_code, 0, result.output.decode())
        return result.output.decode().strip()

    def test_players_topology_flags_and_cleanup(self):
        first_remote = self.launch(1)
        second_remote = self.launch(2)
        self.assertNotEqual(first_remote, second_remote)
        first, second = self.containers(1), self.containers(2)
        self.assertEqual(set(first), {"edge", "jump", "core"})
        self.assertEqual(first["edge"].attrs["HostConfig"]["PortBindings"]["80/tcp"][0]["HostIp"], "127.0.0.1")
        first_networks = {n for c in first.values() for n in c.attrs["NetworkSettings"]["Networks"]}
        second_networks = {n for c in second.values() for n in c.attrs["NetworkSettings"]["Networks"]}
        self.assertTrue(first_networks.isdisjoint(second_networks))
        with self.assertRaises(RuntimeError):
            backend.start_container(self.config, 1, 1, {"FLAG1": "duplicate"})
        self.assertEqual(set(self.containers(1)), {"edge", "jump", "core"})
        self.assertEqual(self.execute(first["edge"], "import os; print(os.environ['LITERAL'])"), "$VALUE")
        for uid, containers in ((1, first), (2, second)):
            for index, service in enumerate(("edge", "jump", "core"), 1):
                environment = dict(value.split("=", 1) for value in containers[service].attrs["Config"]["Env"])
                self.assertEqual({key: value for key, value in environment.items() if key.startswith("FLAG")}, {f"FLAG{index}": f"flag{{u{uid}-{index}}}"})
                self.assertEqual(containers[service].attrs["HostConfig"]["Memory"], 256 * 1024 * 1024)
                self.assertEqual(containers[service].attrs["HostConfig"]["NanoCpus"], 250000000)
            self.execute(containers["edge"], "import urllib.request; urllib.request.urlopen('http://jump/')")
            self.execute(containers["jump"], "import urllib.request; urllib.request.urlopen('http://core/')")
            result = containers["edge"].exec_run(["python3", "-c", "import socket; socket.gethostbyname('core')"])
            self.assertNotEqual(result.exit_code, 0)
            address = next(iter(containers["core"].attrs["NetworkSettings"]["Networks"].values()))["IPAddress"]
            result = containers["edge"].exec_run(["python3", "-c", f"import socket; socket.create_connection(('{address}', 80), timeout=2)"])
            self.assertNotEqual(result.exit_code, 0)
        address = next(iter(second["jump"].attrs["NetworkSettings"]["Networks"].values()))["IPAddress"]
        result = first["edge"].exec_run(["python3", "-c", f"import socket; socket.create_connection(('{address}', 80), timeout=2)"])
        self.assertNotEqual(result.exit_code, 0)
        self.execute(first["core"], "from pathlib import Path; Path('/data/player').write_text('one')")
        self.assertEqual(self.execute(second["core"], "from pathlib import Path; print(Path('/data/player').exists())"), "False")
        (backend.state_root / backend.instance_name(1, 1) / "compose.json").write_text("{")
        backend.destroy_instance(1, 1)
        backend.destroy_instance(1, 1)
        self.assertEqual(len(self.containers(2)), 3)
        backend.destroy_instance(1, 2)
        self.assertEqual(set(backend.avaliable_ports), self.ports)
        for collection in (backend.client.networks, backend.client.volumes):
            self.assertEqual(collection.list(filters={"label": f"{backend.manager_label}={backend.container_name_prefix}"}), [])

    def test_restart_cleans_resources_without_database_access(self):
        self.launch(5)
        pool = MagicMock()
        pool.connection.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = []
        with patch.object(backend, "db_pool", pool):
            backend.init()
        self.assertEqual(self.containers(5), {})
        self.assertEqual(set(backend.avaliable_ports), self.ports)
        for collection in (backend.client.networks, backend.client.volumes):
            self.assertEqual(collection.list(filters={"label": f"{backend.manager_label}={backend.container_name_prefix}"}), [])

    def test_failed_start_releases_every_resource(self):
        self.document["services"]["core"]["command"] = ["python3", "-c", "raise SystemExit(1)"]
        with self.assertRaises(RuntimeError):
            self.launch(3)
        self.assertEqual(self.containers(3), {})
        self.assertEqual(set(backend.avaliable_ports), self.ports)
        for collection in (backend.client.networks, backend.client.volumes):
            self.assertEqual(collection.list(filters={"label": f"{backend.manager_label}={backend.container_name_prefix}"}), [])

    def test_single_container_environment_and_failed_launch(self):
        config = {"image": "python:3.13-slim", "command": ["python3", "-m", "http.server", "80"], "port": 80, "environment": {"SETTING": "kept"}}
        self.addCleanup(backend.destroy_instance, 1, 4)
        backend.start_container(config, 1, 4, {"FLAG1": "flag{single}"})
        container = backend.client.containers.get(backend.instance_name(1, 4))
        environment = container.attrs["Config"]["Env"]
        self.assertIn("SETTING=kept", environment)
        self.assertIn("FLAG1=flag{single}", environment)
        self.assertNotIn("ports", config)
        with self.assertRaises(RuntimeError):
            backend.start_container(config, 1, 4, {"FLAG1": "flag{duplicate}"})
        self.assertEqual(backend.client.containers.get(backend.instance_name(1, 4)).id, container.id)
        backend.destroy_instance(1, 4)
        config["entrypoint"] = ["/blueberry-missing-executable"]
        with self.assertRaises(docker.errors.DockerException):
            backend.start_container(config, 1, 4)
        self.assertEqual(set(backend.avaliable_ports), self.ports)


class ComposeCommandTest(unittest.TestCase):
    def test_does_not_pass_manager_secrets_to_compose(self):
        with patch.dict(os.environ, {"PGSQL_URI": "postgres-secret", "FLAG_GEN_KEY": "flag-secret"}):
            with patch.object(subprocess, "run") as run:
                run.return_value.returncode = 0
                run.return_value.stdout = "{}"
                run.return_value.stderr = ""
                backend.compose_command(["config"], environment={"FLAG1": "player-flag"})
        environment = run.call_args.kwargs["env"]
        self.assertNotIn("PGSQL_URI", environment)
        self.assertNotIn("FLAG_GEN_KEY", environment)
        self.assertEqual(environment["FLAG1"], "player-flag")


if __name__ == "__main__":
    unittest.main()
