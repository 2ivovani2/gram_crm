import copy
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("storage_isolation", ROOT / "infra/kubernetes/scripts/validate-welcome-storage-isolation.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class RetiredStagingTests(unittest.TestCase):
    def test_retirement_requires_no_consumers_and_no_storage_credentials(self):
        namespace = {"metadata": {"labels": {"gramly.tech/contour-state": "retired"}}}
        secret = {"data": {"unrelated": "kept"}}
        resources = [
            {"kind": "Deployment", "spec": {"replicas": 0}},
            {"kind": "CronJob", "spec": {"suspend": True}},
            {"kind": "ScaledObject", "metadata": {"annotations": {"autoscaling.keda.sh/paused-replicas": "0"}}},
            {"kind": "Pod", "status": {"phase": "Succeeded"}},
        ]
        self.assertTrue(module.retired_staging(namespace, resources, secret))
        self.assertFalse(module.retired_staging({}, resources, secret))
        self.assertFalse(module.retired_staging(namespace, resources, {"data": {"WELCOME_S3_SECRET_ACCESS_KEY": ""}}))
        for unsafe in (
            {"kind": "Deployment", "spec": {"replicas": 1}},
            {"kind": "CronJob", "spec": {"suspend": False}},
            {"kind": "ScaledObject"},
            {"kind": "HorizontalPodAutoscaler"},
            {"kind": "Pod", "status": {"phase": "Pending"}},
            {"kind": "Job", "status": {"active": 0}},
            {"kind": "DaemonSet", "status": {"desiredNumberScheduled": 1}},
        ):
            with self.subTest(unsafe=unsafe):
                self.assertFalse(module.retired_staging(namespace, resources + [unsafe], secret))

    def test_active_contours_still_require_distinct_credentials(self):
        candidate = {key: "example" for key in module.FIELDS}
        candidate["WELCOME_S3_ENDPOINT_URL"] = "https://storage.example"
        import base64
        import json
        peer = json.dumps({"data": {key: base64.b64encode(value.encode()).decode() for key, value in candidate.items()}})
        with self.assertRaises(ValueError):
            module.validate(copy.deepcopy(candidate), peer)
