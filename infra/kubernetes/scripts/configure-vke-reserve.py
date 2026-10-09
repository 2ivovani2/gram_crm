#!/usr/bin/env python3
"""Adjust only the two reservations in the provider's kubelet configuration."""
import os
import pathlib
import re
import subprocess
import sys

RESERVES = {"systemReserved": {"cpu": "200m", "memory": "768Mi"},
            "kubeReserved": {"cpu": "300m", "memory": "512Mi"}}
CONFIG = pathlib.Path("/var/lib/kubelet/kubelet-config.yaml")


def configured(source):
    for name, values in RESERVES.items():
        pattern = rf"^{name}:\n(?:[ \t]+[^\n]*\n)+"
        blocks = re.findall(pattern, source, re.MULTILINE)
        if len(blocks) != 1:
            raise ValueError("Expected exactly one provider reservation block")
        block = blocks[0]
        for key, value in values.items():
            block, count = re.subn(rf"^([ \t]+{key}:)[^\n]*$", rf"\1 {value}",
                                   block, flags=re.MULTILINE)
            if count != 1:
                raise ValueError("Expected exactly one reservation value")
        source = source.replace(blocks[0], block, 1)
    return source


def main():
    if sys.argv[1:] != ["--apply"] or os.geteuid() != 0:
        raise SystemExit("Requires root and explicit --apply")
    source = CONFIG.read_text()
    result = configured(source)
    if source == result:
        return
    backup = CONFIG.with_suffix(".yaml.before-gramly-reserve")
    if not backup.exists():
        backup.write_text(source)
        backup.chmod(0o600)
    temporary = CONFIG.with_suffix(".yaml.gramly-new")
    temporary.write_text(result)
    temporary.chmod(CONFIG.stat().st_mode & 0o777)
    os.replace(temporary, CONFIG)
    try:
        subprocess.run(["systemctl", "restart", "kubelet"], check=True, timeout=60)
    except (subprocess.SubprocessError, OSError):
        temporary.write_text(source)
        temporary.chmod(CONFIG.stat().st_mode & 0o777)
        os.replace(temporary, CONFIG)
        subprocess.run(["systemctl", "restart", "kubelet"], check=True, timeout=60)
        raise


if __name__ == "__main__":
    main()
