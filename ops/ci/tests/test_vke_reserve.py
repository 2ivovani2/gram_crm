import importlib.util
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location(
    "reserve", ROOT / "infra/kubernetes/scripts/configure-vke-reserve.py"
)
reserve = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reserve)


class ReserveTests(unittest.TestCase):
    def test_only_reservations_change_and_second_run_is_noop(self):
        source = ("address: 10.1.96.10\nevictionHard:\n    pid.available: 10%\n"
                  "systemReserved:\n    cpu: 100m\n    memory: 100Mi\n"
                  "kubeReserved:\n    cpu: 100m\n    memory: 100Mi\n"
                  "registerNode: true\n")
        result = reserve.configured(source)
        self.assertEqual(result, source.replace("cpu: 100m", "cpu: 200m", 1)
                         .replace("memory: 100Mi", "memory: 768Mi", 1)
                         .replace("cpu: 100m", "cpu: 300m", 1)
                         .replace("memory: 100Mi", "memory: 512Mi", 1))
        self.assertEqual(reserve.configured(result), result)
        with self.assertRaises(ValueError):
            reserve.configured(source.replace("kubeReserved:", "unknown:"))

    def test_failed_restart_restores_original_configuration(self):
        source = "systemReserved:\n    cpu: 100m\n    memory: 100Mi\nkubeReserved:\n    cpu: 100m\n    memory: 100Mi\n"
        with tempfile.TemporaryDirectory() as directory:
            config = pathlib.Path(directory) / "kubelet-config.yaml"
            config.write_text(source)
            with patch.object(reserve, "CONFIG", config), patch.object(reserve.os, "geteuid", return_value=0), patch.object(reserve.sys, "argv", ["reserve", "--apply"]), patch.object(reserve.subprocess, "run", side_effect=[subprocess.CalledProcessError(1, "systemctl"), None]) as restart:
                with self.assertRaises(subprocess.CalledProcessError):
                    reserve.main()
                self.assertEqual(config.read_text(), source)
                self.assertEqual(restart.call_count, 2)


if __name__ == "__main__":
    unittest.main()
