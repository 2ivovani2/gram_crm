import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from s3_credentials import properties


class PropertiesTest(unittest.TestCase):
    def setUp(self):
        self.roles = {role: (f"{role}-identity-000000", f"{role}-credential-000000")
                      for role in ("media", "backup", "restore", "staging")}

    def render(self, **kwargs):
        return properties("upstream-identity-000000", "upstream-credential-000000", self.roles, **kwargs)

    def test_role_mapping_and_restore_read_only(self):
        result = self.render()
        self.assertEqual(set(result), {"media.properties", "backup.properties", "restore.properties", "staging.properties"})
        self.assertIn("s3proxy.bucket-locator.1=gramly-partners\n", result["media.properties"])
        self.assertNotIn("alias-blobstore", result["media.properties"])
        for role, bucket in (("backup", "partners-backup-write"), ("restore", "partners-backup-read")):
            self.assertIn(f"s3proxy.bucket-locator.1={bucket}\n", result[f"{role}.properties"])
            self.assertIn(f"s3proxy.alias-blobstore.{bucket}=gramly-partners-backups\n", result[f"{role}.properties"])
        self.assertIn("s3proxy.read-only-blobstore=true\n", result["restore.properties"])
        self.assertNotIn("read-only-blobstore", result["backup.properties"])

    def test_rejects_shared_identity_or_secret(self):
        self.roles["restore"] = self.roles["backup"]
        with self.assertRaises(ValueError):
            self.render()

    def test_rejects_upstream_reuse(self):
        self.roles["media"] = ("upstream-identity-000000", "upstream-credential-000000")
        with self.assertRaises(ValueError):
            self.render()

    def test_rejects_properties_injection_and_missing_role(self):
        for value in ("valid-identity-000000\ns3proxy.authorization=none", "bad\\u0061credential"):
            self.roles["media"] = ("media-identity-000000", value)
            with self.assertRaises(ValueError):
                self.render()
        del self.roles["restore"]
        with self.assertRaises(ValueError):
            self.render()

    def test_rejects_endpoint_or_region_newline(self):
        for kwargs in ({"endpoint": "https://example.invalid\nanything=true"}, {"region": "us\\nother"}):
            with self.assertRaises(ValueError):
                self.render(**kwargs)


if __name__ == "__main__":
    unittest.main()
