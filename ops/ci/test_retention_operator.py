"""The operator accepts a successful bounded restore, not an incomplete log."""

import importlib.util
import json
import pathlib
import tempfile
import unittest
from datetime import UTC, datetime, timedelta

ROOT = pathlib.Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "retention_operator", ROOT / "infra/kubernetes/scripts/verify-welcome-retention.py"
)
operator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(operator)


class RestoreProofTests(unittest.TestCase):
    def proof(self, finished=True, days=0, foreign_keys=True):
        metadata = {
            "name": "isolated-backup",
            "completed_at": (datetime.now(UTC) - timedelta(days=days)).isoformat(),
        }
        lines = [
            json.dumps(metadata),
            "Restored Hello schema matches source: 0049_dashboard_indexes",
            "hello_schema=0049_dashboard_indexes",
        ]
        lines += [
            f"hello_{name}_has_rows=true"
            for name in ("inbox", "contacts", "flows", "operations")
        ]
        if foreign_keys:
            lines.append("hello_reference_constraints_validated=true")
        if finished:
            lines.append("Restore drill passed.")
        return "\n".join(lines)

    def parse(self, text):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "proof.log"
            path.write_text(text)
            return operator.restore_proof(path)

    def test_successful_proof_is_aggregate_only(self):
        proof = self.parse(self.proof())
        self.assertTrue(proof["passed"])
        self.assertEqual(len(proof["sha256"]), 64)
        self.assertEqual(proof["schema"], "0049_dashboard_indexes")
        self.assertNotIn("contacts", proof)

    def test_unfinished_restore_is_rejected(self):
        with self.assertRaises(AssertionError):
            self.parse(self.proof(finished=False))

    def test_missing_reference_proof_is_rejected(self):
        with self.assertRaises(AssertionError):
            self.parse(self.proof(foreign_keys=False))

    def test_stale_backup_proof_is_rejected(self):
        with self.assertRaises(AssertionError):
            self.parse(self.proof(days=8))


if __name__ == "__main__":
    unittest.main()
