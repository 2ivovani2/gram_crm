"""Read-only, aggregate-only Hello-first release observation.

Only a local Prometheus port-forward is started. No historical table counts,
secrets, raw payloads, or operational mutations. The forward closes on exit.
"""
from __future__ import annotations

import argparse
import json
import socket
import subprocess
import time
from urllib.parse import urlencode
from urllib.request import urlopen

QUERIES = {
    "ready_queues": 'max by(queue,status)(welcome_queue_depth{namespace="gramly-welcome",status="actionable"})',
    "queue_age": 'max by(queue)(welcome_oldest_pending_age_seconds{namespace="gramly-welcome"})',
    "owner_p95": 'histogram_quantile(0.95,sum by(le)(rate(welcome_owner_response_latency_seconds_bucket{namespace="gramly-welcome"}[5m])))',
    "owner_retries": 'sum by(result)(increase(welcome_owner_actions_total{namespace="gramly-welcome",result=~"retry|dependency_retry"}[15m]))',
    "delivery_p95_all": 'histogram_quantile(0.95,sum by(le)(rate(welcome_delivery_schedule_lag_seconds_bucket{namespace="gramly-welcome"}[5m])))',
    "delivery_p99_all": 'histogram_quantile(0.99,sum by(le)(rate(welcome_delivery_schedule_lag_seconds_bucket{namespace="gramly-welcome"}[5m])))',
    "urgent_p95": 'histogram_quantile(0.95,sum by(le)(rate(welcome_urgent_schedule_lag_seconds_bucket{namespace="gramly-welcome"}[5m])))',
    "urgent_p99": 'histogram_quantile(0.99,sum by(le)(rate(welcome_urgent_schedule_lag_seconds_bucket{namespace="gramly-welcome"}[5m])))',
    "webhook_p99": 'histogram_quantile(0.99,sum by(le)(rate(welcome_webhook_duration_seconds_bucket{namespace="gramly-welcome"}[5m])))',
    "expired_greetings": 'sum(increase(welcome_join_request_greetings_total{namespace="gramly-welcome",result="expired"}[15m]))',
    "metrics_updated": 'max by(kind)(welcome_queue_metrics_updated_seconds{namespace="gramly-welcome"})',
    "view_pause": 'max(welcome_view_hello_paused{namespace="gramly-welcome"})',
    "db_cpu": 'sum by(pod)(rate(container_cpu_usage_seconds_total{namespace="gramly-crm",container="postgres"}[5m]))',
    "db_throttling": 'sum by(pod)(rate(container_cpu_cfs_throttled_periods_total{namespace="gramly-crm",container="postgres"}[5m]))/sum by(pod)(rate(container_cpu_cfs_periods_total{namespace="gramly-crm",container="postgres"}[5m]))',
    "db_memory_mib": 'max by(pod)(container_memory_working_set_bytes{namespace="gramly-crm",container="postgres"})/1024/1024',
    "node_ram_percent": '100*(1-node_memory_MemAvailable_bytes/node_memory_MemTotal_bytes)',
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--kubeconfig", required=True)
    args = parser.parse_args()
    k = ["kubectl", "--kubeconfig", args.kubeconfig]
    pod_json = subprocess.check_output([*k, "-n", "gramly-welcome", "get", "pods", "-o", "json"], text=True, timeout=30)
    pods = json.loads(pod_json)["items"]
    print(json.dumps({"pods": [{"name": p["metadata"]["name"], "phase": p["status"]["phase"],
                                 "containers": [{"ready": c["ready"], "restarts": c["restartCount"]}
                                                for c in p["status"].get("containerStatuses", [])]}
                                for p in pods if not p["metadata"].get("deletionTimestamp")]}))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen([*k, "-n", "observability", "port-forward", "service/kube-prometheus-stack-prometheus",
                                f"{port}:9090", "--address=127.0.0.1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(40):
            if process.poll() is not None:
                raise RuntimeError("Prometheus forward stopped")
            try:
                with urlopen(base + "/-/ready", timeout=1) as response:
                    if response.status == 200:
                        break
            except OSError:
                time.sleep(0.25)
        else:
            raise RuntimeError("Prometheus forward unavailable")
        for name, query in QUERIES.items():
            with urlopen(base + "/api/v1/query?" + urlencode({"query": query}), timeout=10) as response:
                data = json.load(response)
            if data.get("status") != "success":
                raise RuntimeError(f"Prometheus query unavailable: {name}")
            print(json.dumps({name: [{"labels": r["metric"], "value": r["value"][1]}
                                    for r in data["data"]["result"]]}))
        with urlopen(base + "/api/v1/rules", timeout=10) as response:
            groups = json.load(response)["data"]["groups"]
        print(json.dumps({"hello_rule_groups": [{"name": g["name"], "health": [r.get("health") for r in g["rules"]],
                                                 "alerts": [{"name": r["name"], "state": r.get("state")}
                                                            for r in g["rules"] if r.get("state") != "inactive"]}
                                                for g in groups if g["name"].startswith("gramly.welcome")]}))
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


if __name__ == "__main__":
    main()
