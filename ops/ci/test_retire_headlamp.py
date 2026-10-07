"""Offline guards for the narrowly scoped Headlamp operator; no cluster calls."""

import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "retire_headlamp",
    Path(__file__).resolve().parents[2] / "infra/kubernetes/scripts/retire-headlamp.py",
)
operator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(operator)


class RemovalGuards(unittest.TestCase):
    def test_shared_sso_keeps_grafana_and_identity(self):
        before = {
            "provider_id": 12,
            "application_id": "id",
            "application_name": "Old",
            "description": "Old",
            "redirects": [
                {"url": operator.GRAFANA, "matching_mode": "strict"},
                {"url": operator.CALLBACK, "matching_mode": "strict"},
                {"url": "https://other.example/callback"},
            ],
        }
        after = operator.retired_sso(before)
        self.assertEqual(after["provider_id"], before["provider_id"])
        self.assertEqual(after["application_id"], before["application_id"])
        self.assertEqual(
            [r["url"] for r in after["redirects"]],
            [operator.GRAFANA, "https://other.example/callback"],
        )
        self.assertEqual(len(before["redirects"]), 3)
        with self.assertRaises(AssertionError):
            operator.retired_sso({**before, "redirects": [{"url": operator.CALLBACK}]})

    def test_sso_does_not_read_or_write_credentials(self):
        before = {
            "provider_id": 12,
            "application_id": "id",
            "application_name": "Old",
            "description": "Old",
            "redirects": [{"url": operator.GRAFANA}, {"url": operator.CALLBACK}],
        }
        after = operator.retired_sso(before)
        self.assertEqual(after["application_name"], before["application_name"])
        self.assertEqual(after["description"], before["description"])
        with patch.object(
            operator, "kube", return_value="GRAMLY_STATE " + json.dumps(after)
        ) as kube:
            self.assertEqual(operator.sso("write", before, after), after)
        code = kube.call_args.args[-1]
        self.assertIn('OAuth2Provider.objects.only("pk","_redirect_uris")', code)
        self.assertIn('p.save(update_fields=["_redirect_uris"])', code)
        self.assertNotIn("client_secret", code)
        self.assertNotIn("signing_key", code)
        self.assertIn("EventAction.MODEL_UPDATED", code)

    def test_gateway_patch_has_cas_and_preserves_other_listener(self):
        resource = {
            "kind": "Gateway",
            "metadata": {
                "name": "gateway",
                "namespace": "traefik-public",
                "resourceVersion": "17",
            },
            "spec": {
                "listeners": [
                    {"hostname": operator.HOST},
                    {"hostname": "grafana.gramly.tech"},
                ]
            },
        }
        with patch.object(operator, "kube") as kube:
            operator.patch_without(
                resource, "listeners", lambda value: value["hostname"] == operator.HOST
            )
        request = json.loads(kube.call_args.args[-1])
        self.assertEqual(
            request[0],
            {"op": "test", "path": "/metadata/resourceVersion", "value": "17"},
        )
        self.assertEqual(request[1]["value"], resource["spec"]["listeners"])
        self.assertEqual(request[2]["value"], [{"hostname": "grafana.gramly.tech"}])
        with patch.object(operator, "kube") as kube:
            operator.patch_without(resource, "listeners", lambda value: False)
            kube.assert_not_called()


if __name__ == "__main__":
    unittest.main()
