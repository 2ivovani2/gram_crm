"""Read a physical base backup and WAL; pause read-only at an explicit recorded LSN."""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

WORK = Path("/work")
DATA = WORK / "pgdata"
SOCKET = WORK / "socket"
STATUS = WORK / "status.json"
SERVER = "gramly-partners-postgres"


def validated(env: dict) -> tuple[str, str, str, str, int]:
    source, endpoint = env.get("BACKUP_SOURCE_URL", ""), env.get("S3_ENDPOINT_URL", "")
    # Only Partners' archive is supported, never Hello or arbitrary shell content.
    if source != "s3://partners-backup-read/cnpg/gramly-partners":
        raise ValueError("Unexpected archive prefix")
    parsed = urlsplit(endpoint)
    if (parsed.scheme != "https" or parsed.hostname != "gramly-partners-s3.gramly-partners.svc.cluster.local"
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.port != 8443 or parsed.path not in ("", "/")):
        raise ValueError("Unexpected S3 endpoint")
    backup, lsn = env.get("BACKUP_ID", ""), env.get("TARGET_LSN", "")
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}", backup):
        raise ValueError("Exact backup ID required")
    if not re.fullmatch(r"[0-9A-F]{1,8}/[0-9A-F]{1,8}", lsn):
        raise ValueError("Recorded target LSN required")
    timeline = int(env.get("TARGET_TIMELINE", "0"))
    if not 1 <= timeline <= 4294967295:
        raise ValueError("Recorded timeline required")
    return source, endpoint, backup, lsn, timeline


def cloud_args(command: str, source: str, endpoint: str) -> list[str]:
    return [command, "--cloud-provider", "aws-s3", "--endpoint-url", endpoint, source, SERVER]


def restore_wal(name: str, destination: str) -> int:
    source, endpoint, _, _, _ = validated(os.environ)
    if not re.fullmatch(r"(?:[0-9A-F]{24}(?:\.partial)?|[0-9A-F]{8}\.history)", name):
        raise ValueError("Invalid WAL filename")
    target = Path(destination).resolve()
    if ((DATA / "pg_wal").is_symlink()
            or not target.is_relative_to((DATA / "pg_wal").resolve())):
        raise ValueError("WAL destination outside restored data")
    result = subprocess.run(cloud_args("barman-cloud-wal-restore", source, endpoint) + [name, str(target)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=False)
    return result.returncode


def postgres_config(lsn: str, timeline: int) -> str:
    return f"""data_directory = '/work/pgdata'
hba_file = '/work/pg_hba.conf'
ident_file = '/work/pg_ident.conf'
listen_addresses = ''
unix_socket_directories = '/work/socket'
unix_socket_permissions = 0700
ssl = off
archive_mode = off
archive_command = ''
primary_conninfo = ''
primary_slot_name = ''
synchronous_standby_names = ''
synchronous_commit = local
default_transaction_read_only = on
hot_standby = on
restore_command = 'python3 /opt/recovery/rehearse.py --restore-wal %f %p'
recovery_target_lsn = '{lsn}'
recovery_target_timeline = '{timeline}'
recovery_target_action = pause
max_connections = 60
shared_buffers = 128MB
max_parallel_workers = 0
max_parallel_workers_per_gather = 0
statement_timeout = 2000
log_statement = 'none'
log_min_messages = fatal
log_min_error_statement = panic
"""


def status(phase: str) -> None:
    STATUS.write_text(json.dumps({"phase": phase, "pg_major": 17}) + "\n")
    print(json.dumps({"phase": phase, "pg_major": 17}), flush=True)


def target_reached(lsn: str) -> bool:
    sql = ("SELECT pg_is_in_recovery() AND pg_is_wal_replay_paused() "
           f"AND pg_last_wal_replay_lsn() >= '{lsn}'::pg_lsn "
           "AND current_setting('default_transaction_read_only') = 'on' "
           "AND current_setting('archive_mode') = 'off' "
           "AND current_setting('primary_conninfo') = ''")
    result = subprocess.run(["psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-h", str(SOCKET),
                             "-U", "postgres", "-d", "postgres", "-c", sql],
                            capture_output=True, text=True, timeout=4, check=False,
                            env={**os.environ, "PGCONNECT_TIMEOUT": "2",
                                 "PGOPTIONS": "-c default_transaction_read_only=on -c statement_timeout=2000"})
    return result.returncode == 0 and result.stdout.strip() == "t"


def rehearse() -> None:
    source, endpoint, backup, lsn, timeline = validated(os.environ)
    if os.geteuid() == 0 or DATA.exists():
        raise ValueError("Use an unprivileged process and a new empty work volume")
    status("restoring_base")
    subprocess.run(cloud_args("barman-cloud-restore", source, endpoint) + [backup, str(DATA)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800, check=True)
    if (DATA.is_symlink() or (DATA / "PG_VERSION").is_symlink()
            or (DATA / "PG_VERSION").read_text().strip() != "17"
            or (DATA / "pg_wal").is_symlink() or any((DATA / "pg_tblspc").iterdir())):
        raise ValueError("Expected PostgreSQL17 with local WAL and no external tablespaces")
    DATA.chmod(0o700)
    # Discard restored connection/configuration state before starting the isolated copy.
    (DATA / "postgresql.auto.conf").unlink(missing_ok=True)
    (DATA / "postgresql.auto.conf").write_text("# Isolated physical-restore rehearsal\n")
    for name in ("standby.signal", "postmaster.pid", "postmaster.opts"):
        (DATA / name).unlink(missing_ok=True)
    (DATA / "recovery.signal").touch()
    SOCKET.mkdir(mode=0o700)
    (WORK / "pg_hba.conf").write_text("local all all trust\n")
    (WORK / "pg_ident.conf").write_text("")
    (WORK / "postgresql.conf").write_text(postgres_config(lsn, timeline))
    status("replaying_wal")
    with (WORK / "postgres-private.log").open("w") as log:
        process = subprocess.Popen(["postgres", "-D", str(DATA), "-c",
                                    "config_file=/work/postgresql.conf"],
                                   cwd=DATA, stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + 900
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError("Restored PostgreSQL exited before reaching target")
                try:
                    if target_reached(lsn):
                        break
                except subprocess.TimeoutExpired:
                    pass
                time.sleep(2)
            else:
                raise TimeoutError("Recorded archive target was not reached")
            status("ready_read_only")
            # Keep paused recovery available only for operator Unix-socket SQL until pod deadline.
            process.wait()
            raise RuntimeError("Restored PostgreSQL stopped")
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def self_check() -> None:
    sample = {"BACKUP_SOURCE_URL": "s3://partners-backup-read/cnpg/gramly-partners",
              "S3_ENDPOINT_URL": "https://gramly-partners-s3.gramly-partners.svc.cluster.local:8443",
              "BACKUP_ID": "20261102T120000",
              "TARGET_LSN": "0/7000000", "TARGET_TIMELINE": "1"}
    assert validated(sample)[2:] == ("20261102T120000", "0/7000000", 1)
    for key, bad in (("TARGET_LSN", "0/1'; SELECT 1;--"), ("TARGET_TIMELINE", "0"),
                     ("BACKUP_ID", "latest"), ("BACKUP_SOURCE_URL", "s3://gramly-backups/cnpg/hello"),
                     ("S3_ENDPOINT_URL", "https://localhost")):
        try:
            validated({**sample, key: bad})
        except ValueError:
            continue
        raise AssertionError("Unsafe recovery input accepted: " + key)
    config = postgres_config("0/7000000", 1)
    for required in ("archive_mode = off", "listen_addresses = ''", "default_transaction_read_only = on",
                     "primary_conninfo = ''", "recovery_target_action = pause"):
        assert required in config
    assert "barman-cloud-restore" == cloud_args("barman-cloud-restore", sample["BACKUP_SOURCE_URL"],
                                               sample["S3_ENDPOINT_URL"])[0]
    print("Recovery input/config self-check passed; no archive was contacted")


def terminate(*_: object) -> None:
    raise KeyboardInterrupt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-check", action="store_true")
    parser.add_argument("--check-ready", action="store_true")
    parser.add_argument("--restore-wal", nargs=2, metavar=("WAL_NAME", "DESTINATION"))
    args = parser.parse_args()
    if args.self_check:
        self_check()
        return 0
    if args.check_ready:
        try:
            return 0 if json.loads(STATUS.read_text())["phase"] == "ready_read_only" else 1
        except (OSError, ValueError, KeyError):
            return 1
    try:
        if args.restore_wal:
            return restore_wal(*args.restore_wal)
        signal.signal(signal.SIGTERM, terminate)
        rehearse()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt):
        # Never emit tool errors, SQL, credentials, or archive contents into Kubernetes logs.
        if not args.restore_wal:
            status("failed")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
