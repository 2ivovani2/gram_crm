import base64
import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("runner_network", ROOT / "ops/ci/reconcile_runner_network.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class RunnerNetworkTests(unittest.TestCase):
    def test_existing_credentials_and_other_settings_are_preserved(self):
        config = 'container:\n  network: bridge\n  privileged: false\nserver:\n  connections:\n    gramly:\n      uuid: example-id\n      token: synthetic-secret\n'
        secret = {"data": {"config.yml": base64.b64encode(config.encode()).decode(), "other": "unchanged"}}
        patch = module.secret_patch(secret)
        result = base64.b64decode(patch["data"]["config.yml"]).decode()
        self.assertEqual(result, config.replace("network: bridge", 'network: ""').replace(
            "server:\n", '  docker_host: "-"\n  valid_volumes: []\nserver:\n'))
        self.assertEqual(list(patch["data"]), ["config.yml"])
        self.assertIsNone(module.secret_patch({"data": patch["data"]}))

    def test_existing_job_daemon_access_is_removed_with_identity_preserved(self):
        config = ('runner:\n  capacity: 1\n  envs:\n    DOCKER_HOST: tcp://172.17.0.1:2375\n'
                  '    TEST_VALUE: kept\ncache:\n  enabled: false\ncontainer:\n  network: bridge\n'
                  '  privileged: true\n  docker_host: tcp://172.17.0.1:2375\n'
                  '  valid_volumes:\n    - "**"\nserver:\n  connections:\n'
                  '    gramly:\n      uuid: existing-id\n      token: synthetic-secret\n')
        secret = {"data": {"config.yml": base64.b64encode(config.encode()).decode()}}
        patch = module.secret_patch(secret)
        result = base64.b64decode(patch["data"]["config.yml"]).decode()
        self.assertNotIn("2375", result)
        self.assertNotIn("DOCKER_HOST", result)
        self.assertIn('  docker_host: "-"\n', result)
        self.assertIn('  privileged: false\n  docker_host: "-"\n  valid_volumes: []\n', result)
        self.assertIn('    TEST_VALUE: kept\n', result)
        self.assertIn(config[config.index("server:\n"):], result)
        self.assertIsNone(module.secret_patch({"data": patch["data"]}))

    def test_empty_job_env_stays_a_mapping(self):
        config = 'runner:\n  envs:\n    DOCKER_HOST: tcp://172.17.0.1:2375\ncontainer:\n'
        result = module.private_daemon(config)
        self.assertIn('runner:\n  envs: {}\ncontainer:\n', result)

    def test_ambiguous_job_env_or_daemon_configuration_is_refused(self):
        for config in ('runner:\n  envs: {DOCKER_HOST: unsafe}\ncontainer:\n',
                       'runner:\n  envs:\n  envs:\ncontainer:\n',
                       'container:\n  docker_host: unsafe\n  docker_host: unsafe\n'):
            with self.subTest(config=config), self.assertRaises(ValueError):
                module.private_daemon(config)

    def test_commented_container_and_indentless_volumes_are_reconciled(self):
        config = 'container: # standard comment\n  valid_volumes:\n  - "**"\nserver:\n  connections: {}\n'
        updated = module.private_daemon(module.automatic_network(config))
        self.assertIn('container: # standard comment\n', updated)
        self.assertNotIn('  - "**"', updated)
        self.assertIn('  valid_volumes: []\n', updated)
        self.assertEqual(module.private_daemon(updated), updated)

    def test_commented_runner_env_block_is_preserved(self):
        config = ('runner: # worker\n  envs: # jobs\n    DOCKER_HOST: tcp://172.17.0.1:2375\n'
                  '    LEGITIMATE: preserved\ncontainer: # runtime\n')
        updated = module.private_daemon(module.automatic_network(config))
        self.assertNotIn("2375", updated)
        self.assertIn("    LEGITIMATE: preserved\n", updated)

    def test_existing_runner_is_not_mutated_before_idle_confirmation(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            kubectl = directory / "kubectl"
            log = directory / "calls"
            kubectl.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$GRAMLY_TEST_CALLS"\nexit 0\n')
            kubectl.chmod(0o755)
            env = {**os.environ, "PATH": str(directory) + os.pathsep + os.environ["PATH"],
                   "KUBECONFIG": str(directory / "synthetic-config"),
                   "GRAMLY_TEST_CALLS": str(log), "RUNNER_IDLE_CONFIRMED": "false"}
            result = subprocess.run(["bash", str(ROOT / "infra/kubernetes/scripts/deploy-forgejo-runner.sh")],
                                    env=env, capture_output=True, text=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("RUNNER_IDLE_CONFIRMED=true", result.stderr)
            calls = log.read_text()
            for forbidden in (" apply", " patch", " create", "rollout restart", " exec"):
                self.assertNotIn(forbidden, calls)

    def test_missing_network_is_inserted_in_container_only(self):
        config = "runner:\n  network: untouched\ncontainer:\n  privileged: false\nserver:\n  connections: {}\n"
        self.assertEqual(module.automatic_network(config), config.replace("container:\n", 'container:\n  network: ""\n'))

    def test_duplicate_or_inline_container_refused(self):
        for config in ("container: {network: bridge}\n", "container:\n  network: bridge\n  network: host\n", "container:\ncontainer:\n"):
            with self.subTest(config=config), self.assertRaises(ValueError):
                module.automatic_network(config)

    def test_ci_postgres_uses_service_dns_and_network_guard_precedes_migrations(self):
        workflow = (ROOT / ".forgejo/workflows/quality.yml").read_text()
        self.assertIn("@postgres:5432/gramly_welcome_test", workflow)
        self.assertLess(workflow.index("Verify PostgreSQL service DNS"), workflow.index("alembic upgrade head"))


if __name__ == "__main__":
    unittest.main()
