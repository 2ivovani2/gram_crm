from __future__ import annotations

import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[3]


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "ops/partners" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release = load("render_release")
recovery = load("render_recovery")
stub = load("dependency_stub")
rehearsal = load("recovery/rehearse")
API = "docker.io/gramly/partners@sha256:" + "a" * 64
WEB = "docker.io/gramly/welcome-web@sha256:" + "b" * 64
RECOVERY = "docker.io/gramly/partners-recovery@sha256:" + "c" * 64
RECOVERY_ENV = {"BACKUP_SOURCE_URL": "s3://partners-backup-read/cnpg/gramly-partners",
                "S3_ENDPOINT_URL": "https://gramly-partners-s3.gramly-partners.svc.cluster.local:8443",
                "BACKUP_ID": "20261102T120000",
                "TARGET_LSN": "0/7000000", "TARGET_TIMELINE": "1"}


class DependencyStubHTTPTests(unittest.TestCase):
    def setUp(self):
        with stub.LOCK:
            stub.STATE.update(mode="normal", calls=0, message_id=0, webhooks={})

    def handle(self, path, body, content_type="application/json", content_length=None):
        wire = (f"POST {path} HTTP/1.0\r\nContent-Type: {content_type}\r\n"
                f"Content-Length: {len(body) if content_length is None else content_length}\r\n\r\n").encode() + body
        request, response, logs = Mock(), io.BytesIO(), io.StringIO()
        request.makefile.return_value = io.BytesIO(wire)
        request.sendall.side_effect = response.write
        with redirect_stdout(logs), redirect_stderr(logs):
            stub.Handler(request, ("127.0.0.1", 1), Mock())
        headers, result = response.getvalue().split(b"\r\n\r\n", 1)
        self.assertNotIn("synthetic-token", logs.getvalue())
        self.assertNotIn("SYNTHETIC_VIDEO_PRIVATE", logs.getvalue())
        return int(headers.split()[1]), json.loads(result)

    def multipart(self, *, data=None, content_type="video/mp4"):
        request = httpx.Request("POST", "http://staging.invalid/", data=data or {"chat_id": "88", "protect_content": "true"},
                                files={"video_note": ("circle.mp4", b"\x00\xffSYNTHETIC_VIDEO_PRIVATE", content_type)})
        return request.read(), request.headers["Content-Type"]

    def test_real_handler_accepts_client_multipart_and_serializes_video_message_without_retaining_video(self):
        body, content_type = self.multipart()
        payload = stub.parse_payload(content_type, body)
        self.assertEqual(payload, {"chat_id": 88, "protect_content": True, "video_note": "staging-upload"})
        status, reply = self.handle("/telegram/bot123:synthetic-token/sendVideoNote", body, content_type)
        self.assertEqual(status, 200)
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["result"]["message_id"], 1)
        self.assertEqual(reply["result"]["chat"], {"id": 88, "type": "private"})
        self.assertEqual(reply["result"]["video_note"]["file_id"], "staging-video-note")
        self.assertIsInstance(reply["result"]["date"], int)
        self.assertNotIn("SYNTHETIC_VIDEO_PRIVATE", json.dumps(stub.STATE))

    def test_stars_test_path_returns_only_a_synthetic_invoice_link(self):
        status, reply = self.handle("/control", b'{"mode":"normal"}', "application/x-www-form-urlencoded")
        self.assertEqual((status, reply["mode"]), (200, "normal"))
        body = json.dumps({"title": "Synthetic", "currency": "XTR", "provider_token": "",
                           "prices": [{"label": "Synthetic", "amount": 1}]}).encode()
        status, reply = self.handle("/telegram/bot123:synthetic-token/test/createInvoiceLink", body)
        self.assertEqual(status, 200)
        self.assertEqual(reply, {"ok": True, "result": "https://t.me/$gramly_partners_staging_invoice"})

    def test_rejects_oversized_requests_video_and_form_overhead(self):
        path = "/telegram/bot123:synthetic-token/sendVideoNote"
        body, content_type = self.multipart()
        self.assertEqual(self.handle(path, b"unread", content_type, stub.MAX_MULTIPART_BYTES + 1)[0], 413)
        self.assertEqual(self.handle(path, b"unread", content_length=stub.MAX_FORM_BYTES + 1)[0], 413)
        with patch.object(stub, "MAX_VIDEO_BYTES", 1):
            self.assertEqual(self.handle(path, body, content_type)[0], 413)
        body, content_type = self.multipart(data={"chat_id": "88", "padding": "x" * stub.MAX_FORM_BYTES})
        self.assertEqual(self.handle(path, body, content_type)[0], 413)
        self.assertEqual(stub.STATE["calls"], 0)

    def test_rejects_malformed_missing_or_excessive_parts_before_telegram_effects(self):
        path = "/telegram/bot123:synthetic-token/sendVideoNote"
        body, content_type = self.multipart()
        invalid_media, invalid_content_type = self.multipart(content_type="text/plain")
        many_parts, many_content_type = self.multipart(data={str(index): "x" for index in range(17)})
        cases = [(body, "multipart/form-data", path), (body[:-4], content_type, path),
                 (invalid_media, invalid_content_type, path), (many_parts, many_content_type, path),
                 (body, content_type, "/control"), (b"[]", "application/json", path)]
        for data, header, target in cases:
            with self.subTest(header=header, target=target):
                self.assertEqual(self.handle(target, data, header)[0], 400)
        self.assertEqual(self.handle(path, body, content_type, len(body) + 1)[0], 400)
        self.assertEqual(stub.STATE["calls"], 0)


class ReleaseTests(unittest.TestCase):
    def test_rejects_mutable_and_cluster_registry_images(self):
        for image in ("gramly/partners:latest", "docker.io/gramly/partners:main",
                      "git.gramly.tech/gramly/partners@sha256:" + "a" * 64):
            with self.subTest(image=image), self.assertRaises(ValueError):
                release.validate_image(image)
        self.assertEqual(release.validate_image(API), API)

    def test_production_requires_real_slo_measurements_for_exact_images(self):
        gates = {key: True for key in ("green_ci", "staging_passed", "backup_restore_passed",
                                      "failure_tests_passed", "capacity_cost_approved", "joint_load_passed")}
        gates.update(api_image=API, web_image=WEB, evidence_url="reviewable-staging-report",
                     hello_slo={"owner_p95_seconds": 2, "urgent_p95_seconds": 3,
                                "urgent_p99_seconds": 8, "webhook_p99_seconds": 0.2,
                                "lost_committed_events": 0, "new_expired_greetings": 0})
        release.validate_gates(gates, API, WEB)
        for value in (None, "0", float("nan"), float("inf"), 6):
            gates["hello_slo"]["owner_p95_seconds"] = value
            with self.subTest(value=value), self.assertRaises((TypeError, ValueError)):
                release.validate_gates(gates, API, WEB)

    def test_staging_uses_pilot_database_without_new_paid_storage(self):
        with self.assertRaises(ValueError):
            release.render("staging", API, WEB)
        docs = release.render("staging", API, WEB, shared_pilot_cluster=True)
        gateway = next(d for d in docs if d["kind"] == "Gateway")
        self.assertEqual(gateway["spec"]["listeners"][0]["tls"]["certificateRefs"][0]["name"],
                         "partners-staging-gramly-tech-tls")
        self.assertFalse(any(d["metadata"].get("labels", {}).get("app.kubernetes.io/component") == "s3-broker"
                             for d in docs))
        self.assertFalse(any(d["kind"] in {"Cluster", "ObjectStore", "ScheduledBackup", "PersistentVolumeClaim"}
                             for d in docs))
        self.assertTrue(all(d["spec"]["template"]["spec"]["priorityClassName"] ==
                            "gramly-partners-staging-background" for d in docs if d["kind"] == "Deployment"))
        quota = next(d for d in docs if d["kind"] == "ResourceQuota")
        self.assertEqual(quota["spec"]["hard"]["persistentvolumeclaims"], "0")
        for d in docs:
            if d["metadata"].get("namespace") == "gramly-welcome":
                self.assertTrue(d["metadata"]["name"].endswith("-staging"))
        job = next(d for d in docs if d["kind"] == "Job")
        self.assertEqual(job["spec"]["template"]["spec"]["priorityClassName"],
                         "gramly-partners-staging-background")
        self.assertEqual(job["spec"]["template"]["metadata"]["labels"]["app.kubernetes.io/part-of"],
                         "gramly-partners-staging")
        config = next(d for d in docs if d["kind"] == "ConfigMap"
                      and "PARTNERS_DATABASE_POOL_SIZE" in d.get("data", {}))
        self.assertIn("partners-dependency-stub", config["data"]["PARTNERS_HELLO_REGISTRY_URL"])
        self.assertIn("partners-dependency-stub", config["data"]["PARTNERS_TELEGRAM_API_BASE_URL"])
        self.assertEqual(config["data"]["PARTNERS_PUBLIC_REGISTRATION_ENABLED"], "false")
        self.assertEqual(config["data"]["PARTNERS_SUPER_ADMIN_SSO_GROUPS"], "[]")
        self.assertEqual(config["data"]["PARTNERS_S3_BUCKET_NAME"], "gramly-partners-staging")
        self.assertEqual(config["data"]["PARTNERS_S3_ENDPOINT_URL"],
                         "https://gramly-partners-s3.gramly-partners.svc.cluster.local:8443")
        fixtures = [d for d in docs if d["metadata"]["name"] == "partners-dependency-stub"]
        self.assertTrue(fixtures)
        fixture_selector = {"matchLabels": {"app.kubernetes.io/name": "partners-dependency-stub"}}
        fixture_policy = next(d for d in docs if d["metadata"]["name"] == "partners-fixture-only")
        self.assertEqual(fixture_policy["spec"]["podSelector"], fixture_selector)
        to_fixture = next(d for d in docs if d["metadata"]["name"] == "partners-to-fixture")
        self.assertEqual(to_fixture["spec"]["egress"][0]["to"][0]["podSelector"], fixture_selector)
        self.assertFalse(any(d["metadata"]["name"] == "partners-dependency-stub"
                             for d in release.render("production", API, WEB)))
        database_policy = [d for d in docs if d["metadata"]["name"] == "partners-staging-to-pilot-db"]
        self.assertEqual({d["metadata"]["namespace"] for d in database_policy},
                         {"gramly-partners", "gramly-partners-staging"})
        media_policy = next(d for d in docs if d["metadata"]["name"] == "partners-staging-to-s3")
        self.assertEqual(media_policy["spec"]["podSelector"]["matchExpressions"][0]["values"],
                         ["gramly-partners-staging-api", "gramly-partners-staging-worker"])
        broker_policy = next(d for d in release.render("production", API, WEB)
                             if d["kind"] == "NetworkPolicy" and d["metadata"]["name"] == "partners-s3")
        sources = broker_policy["spec"]["ingress"][0]["from"]
        self.assertEqual(sources[0]["podSelector"]["matchExpressions"][0]["values"],
                         ["gramly-partners-api", "gramly-partners-worker"])
        self.assertEqual(sources[2]["podSelector"]["matchExpressions"][0]["values"],
                         ["gramly-partners-staging-api", "gramly-partners-staging-worker"])

    def test_staging_fixture_tracks_webhook_and_injects_telegram_cooldown(self):
        with stub.LOCK:
            stub.STATE.update(mode="normal", calls=0, message_id=0, webhooks={})
        self.assertEqual(stub.telegram_reply(123, "getMe", {})[1]["result"]["id"], 123)
        stub.telegram_reply(123, "setWebhook", {"url": "https://synthetic.invalid/webhooks/clients/1"})
        self.assertEqual(stub.telegram_reply(123, "getWebhookInfo", {})[1]["result"]["url"],
                         "https://synthetic.invalid/webhooks/clients/1")
        with stub.LOCK:
            stub.STATE["mode"] = "telegram_429"
        status, result = stub.telegram_reply(123, "sendMessage", {})
        self.assertEqual(status, 429)
        self.assertEqual(result["parameters"]["retry_after"], 2)
        with stub.LOCK:
            stub.STATE["mode"] = "normal"

    def test_runtime_is_bounded_and_requires_approved_capacity(self):
        docs = release.render("production", API, WEB)
        config = next(d for d in docs if d["kind"] == "ConfigMap"
                      and "PARTNERS_DATABASE_POOL_SIZE" in d.get("data", {}))
        self.assertEqual(config["data"]["PARTNERS_PUBLIC_REGISTRATION_ENABLED"], "true")
        for d in docs:
            if d["kind"] != "Deployment":
                continue
            self.assertEqual(d["spec"]["replicas"], 2)
            pod = d["spec"]["template"]["spec"]
            self.assertFalse(pod["automountServiceAccountToken"])
            self.assertEqual(pod["nodeSelector"].get("gramly.tech/partners-capacity"), "approved")
            if pod["containers"][0]["name"] in {"api", "worker", "web"}:
                self.assertEqual(pod["containers"][0]["image"], WEB if d["metadata"]["name"].endswith("web") else API)
        priority = next(d for d in docs if d["kind"] == "PriorityClass")
        self.assertEqual(priority["preemptionPolicy"], "Never")
        cluster = next(d for d in docs if d["kind"] == "Cluster")
        self.assertEqual(cluster["spec"]["postgresql"]["synchronous"]["dataDurability"], "required")

    def test_s3_uses_separate_identities_and_does_not_replace_pinned_broker_images(self):
        docs = release.render("production", API, WEB)
        broker = next(d for d in docs if d["kind"] == "Deployment"
                      and d["metadata"]["name"] == "gramly-partners-s3")
        for container in broker["spec"]["template"]["spec"]["containers"]:
            self.assertRegex(container["image"], r"^docker\.io/.+@sha256:[a-f0-9]{64}$")
            self.assertNotIn(container["image"], (API, WEB))
        store = next(d["spec"]["configuration"] for d in docs if d["kind"] == "ObjectStore")
        self.assertEqual(store["destinationPath"], "s3://partners-backup-write/cnpg/gramly-partners")
        self.assertEqual(store["endpointCA"], {"name": "gramly-partners-s3-ca", "key": "ca.crt"})
        for d in docs:
            if d["kind"] != "Deployment" or d["metadata"]["name"] == "gramly-partners-s3":
                continue
            spec = d["spec"]["template"]["spec"]
            self.assertFalse(any(v.get("secret", {}).get("secretName") == "gramly-partners-s3-broker"
                                 for v in spec.get("volumes", [])))

    def test_migration_pod_has_database_egress_without_runtime_https_access(self):
        for environment in ("production", "staging"):
            with self.subTest(environment=environment):
                docs = release.render(environment, API, WEB, shared_pilot_cluster=True)
                job = next(d for d in docs if d["kind"] == "Job")
                labels = job["spec"]["template"]["metadata"]["labels"]
                policy = next(d["spec"] for d in docs if d["kind"] == "NetworkPolicy"
                              and d["metadata"]["name"] == "partners-migration-egress")
                self.assertTrue(all(labels.get(k) == v
                                    for k, v in policy["podSelector"]["matchLabels"].items()))
                self.assertEqual(policy["egress"], [{
                    "to": [{"podSelector": {"matchLabels": {
                        "cnpg.io/cluster": job["metadata"]["namespace"] + "-postgres"}}}],
                    "ports": [{"protocol": "TCP", "port": 5432}],
                }])

    def test_replication_readiness_exposes_only_boolean_to_app(self):
        docs = release.render("production", API, WEB)
        cluster = next(d for d in docs if d["kind"] == "Cluster")
        sql = cluster["spec"]["bootstrap"]["initdb"]["postInitApplicationSQL"]
        self.assertIn("RETURNS boolean", sql[0])
        self.assertIn("SECURITY DEFINER SET search_path = pg_catalog", sql[0])
        self.assertIn("state = ''streaming'' AND sync_state IN (''sync'', ''quorum'')", sql[0])
        staging_sql = (ROOT / "ops/partners/bootstrap_staging.sql").read_text()
        self.assertIn("state = ''streaming'' AND sync_state IN (''sync'', ''quorum'')", staging_sql)
        self.assertEqual(cluster["spec"]["postgresql"]["synchronous"]["method"], "any")
        self.assertIn("REVOKE ALL ON FUNCTION public.partners_sync_ready() FROM PUBLIC", sql[1])
        self.assertIn("GRANT EXECUTE ON FUNCTION public.partners_sync_ready() TO gramly_partners", sql[2])
        self.assertNotIn("pg_monitor", "\n".join(sql))

    def test_public_web_does_not_forward_admin_headers_or_routes(self):
        conf = (ROOT / "infra/kubernetes/apps/partners/nginx.conf").read_text()
        self.assertIn("location /api/admin/ { return 404; }", conf)
        self.assertIn('proxy_set_header X-authentik-groups "";', conf)
        self.assertIn("location = / { try_files /partners.html =404;", conf)
        shared = (ROOT / "services/welcome-web/nginx.conf").read_text()
        block = shared.split("location ^~ /api/admin/v1/partners/", 1)[1].split("\n    }", 1)[0]
        self.assertIn("resolver kube-dns.kube-system.svc.cluster.local", block)
        self.assertIn("proxy_pass http://$partners_upstream$request_uri", block)
        self.assertIn("$http_x_forwarded_groups", block)
        self.assertIn('proxy_set_header X-Gramly-Partners-Admin-Secret "";', block)
        self.assertIn("include /etc/nginx/partners-admin/*.conf", block)

    def test_admin_proxy_proof_is_not_shared_with_workers(self):
        docs = release.render("production", API, WEB)
        for d in docs:
            if d["kind"] != "Deployment":
                continue
            container = d["spec"]["template"]["spec"]["containers"][0]
            proof = [env for env in container.get("env", []) if env["name"] == "PARTNERS_ADMIN_PROXY_SECRET"]
            if container["name"] == "api":
                self.assertEqual(proof[0]["valueFrom"]["secretKeyRef"],
                                 {"name": "gramly-partners-admin-auth", "key": "secret"})
            else:
                self.assertEqual(proof, [])
        web = yaml.safe_load_all((ROOT / "infra/kubernetes/base/welcome-web/app.yaml").read_text())
        deployment = next(d for d in web if d["kind"] == "Deployment")
        volume = next(v for v in deployment["spec"]["template"]["spec"]["volumes"]
                      if v["name"] == "partners-admin-proxy")
        self.assertTrue(volume["secret"]["optional"])

    def test_rules_have_prometheus_selector(self):
        docs = yaml.safe_load_all((ROOT / "infra/kubernetes/apps/partners/monitoring.yaml").read_text())
        for d in docs:
            self.assertEqual(d["metadata"]["labels"]["release"], "kube-prometheus-stack")

    def test_recovery_cannot_create_paid_storage_or_a_public_database(self):
        with self.assertRaises(ValueError):
            recovery.recovery_documents("gramly-partners", RECOVERY, "20261102T120000", "0/7000000", 1)
        docs = recovery.recovery_documents("gramly-partners-restore-ci", RECOVERY,
                                           "20261102T120000", "0/7000000", 1)
        self.assertEqual({d["kind"] for d in docs}, {"Namespace", "ResourceQuota", "NetworkPolicy", "Pod"})
        pod = next(d["spec"] for d in docs if d["kind"] == "Pod")
        self.assertEqual(pod["priorityClassName"], "gramly-partners-background")
        self.assertEqual(pod["nodeSelector"], {"gramly.tech/partners-capacity": "approved"})
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertEqual(pod["activeDeadlineSeconds"], 3600)
        self.assertTrue(all(set(v) == {"name", "emptyDir"} for v in pod["volumes"] if v["name"] != "s3-ca"))
        ca = next(v for v in pod["volumes"] if v["name"] == "s3-ca")
        self.assertEqual(ca["secret"]["items"], [{"key": "ca.crt", "path": "ca.crt"}])
        self.assertEqual(pod["volumes"][0]["emptyDir"]["sizeLimit"], "32Gi")
        container = pod["containers"][0]
        self.assertEqual(container["image"], RECOVERY)
        self.assertNotIn("ports", container)
        self.assertEqual(container["resources"]["requests"]["ephemeral-storage"], "34Gi")
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
        policy = next(d["spec"] for d in docs if d["kind"] == "NetworkPolicy")
        self.assertEqual(policy["ingress"], [])
        quota = next(d["spec"]["hard"] for d in docs if d["kind"] == "ResourceQuota")
        self.assertEqual(quota["persistentvolumeclaims"], "0")

    def test_recovery_requires_an_immutable_image_and_exact_target(self):
        args = ["gramly-partners-restore-ci", RECOVERY, "20261102T120000", "0/7000000", 1]
        for index, bad in ((1, "docker.io/gramly/partners-recovery:latest"), (2, "latest"),
                           (3, "0/1'; SELECT1--"), (4, 0), (4, True)):
            changed = args.copy()
            changed[index] = bad
            with self.subTest(index=index, value=bad), self.assertRaises(ValueError):
                recovery.recovery_documents(*changed)
        cluster = next(d for d in yaml.safe_load_all(
            (ROOT / "infra/kubernetes/apps/partners/postgres.yaml").read_text()) if d["kind"] == "Cluster")
        dockerfile = (ROOT / "ops/partners/recovery/Dockerfile").read_text()
        self.assertEqual(dockerfile.splitlines()[0], "FROM " + cluster["spec"]["imageName"])
        self.assertIn("-t trixie barman-cli-cloud", dockerfile)

    def test_recovery_self_check_and_wal_path_guards_without_network(self):
        rehearsal.self_check()
        with patch.dict(os.environ, RECOVERY_ENV, clear=True), patch.object(rehearsal.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertEqual(rehearsal.restore_wal("000000010000000000000001", "/work/pgdata/pg_wal/RECOVERYXLOG"), 0)
            self.assertEqual(run.call_args.args[0][0], "barman-cloud-wal-restore")
            for name, path in (("../bad", "/work/pgdata/pg_wal/RECOVERYXLOG"),
                               ("000000010000000000000001", "/tmp/outside")):
                with self.subTest(name=name, path=path), self.assertRaises(ValueError):
                    rehearsal.restore_wal(name, path)
            self.assertEqual(run.call_count, 1)

    def test_recovery_discards_source_connection_state_and_waits_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            data = work / "pgdata"
            def fake_base_restore(*args, **kwargs):
                data.mkdir()
                (data / "pg_wal").mkdir()
                (data / "pg_tblspc").mkdir()
                (data / "PG_VERSION").write_text("17\n")
                (data / "postgresql.auto.conf").write_text("primary_conninfo = 'private-source-connection'\n")
                (data / "standby.signal").touch()
            process = Mock()
            process.poll.return_value = None
            process.wait.side_effect = [KeyboardInterrupt, 0]
            with patch.multiple(rehearsal, WORK=work, DATA=data, SOCKET=work / "socket",
                                STATUS=work / "status.json"), \
                    patch.dict(os.environ, RECOVERY_ENV, clear=True), \
                    patch.object(rehearsal.os, "geteuid", return_value=26), \
                    patch.object(rehearsal.subprocess, "run", side_effect=fake_base_restore) as restore, \
                    patch.object(rehearsal.subprocess, "Popen", return_value=process), \
                    patch.object(rehearsal, "target_reached", return_value=True), \
                    self.assertRaises(KeyboardInterrupt):
                rehearsal.rehearse()
            self.assertEqual(restore.call_args.args[0][0], "barman-cloud-restore")
            self.assertNotIn("private-source-connection", (data / "postgresql.auto.conf").read_text())
            self.assertFalse((data / "standby.signal").exists())
            self.assertTrue((data / "recovery.signal").exists())
            self.assertIn("recovery_target_action = pause", (work / "postgresql.conf").read_text())
            process.send_signal.assert_called_once()

    def test_recovery_does_not_report_target_ready_before_read_only_pause(self):
        with patch.object(rehearsal.subprocess, "run") as run:
            run.return_value.returncode = 0
            for output, expected in (("f\n", False), ("\n", False), ("t\n", True)):
                run.return_value.stdout = output
                self.assertEqual(rehearsal.target_reached("0/7000000"), expected)
            sql = run.call_args.args[0][-1]
            self.assertIn("pg_is_in_recovery() AND pg_is_wal_replay_paused()", sql)
            self.assertIn("default_transaction_read_only", sql)


if __name__ == "__main__":
    unittest.main()
