from __future__ import annotations

import json
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]


def render(path: str) -> list[dict]:
    result = subprocess.check_output(["kubectl", "kustomize", str(ROOT / path)], text=True, timeout=30)
    return [doc for doc in yaml.safe_load_all(result) if doc]


def test_both_products_have_equal_nonpreempting_priority_and_bounded_workers() -> None:
    priorities = list(yaml.safe_load_all((ROOT / "infra/kubernetes/platform/scheduling/priorities.yaml").read_text()))
    by_name = {doc["metadata"]["name"]: doc for doc in priorities}
    assert by_name["gramly-business-critical"]["value"] > by_name["gramly-background"]["value"]
    assert all(doc["preemptionPolicy"] == "Never" and not doc["globalDefault"] for doc in priorities)
    hello = render("infra/kubernetes/overlays/production/welcome-cutover")
    partners = render("infra/kubernetes/apps/partners")
    for docs, prefix in ((hello, "gramly-welcome"), (partners, "gramly-partners")):
        deployments = {d["metadata"]["name"]: d for d in docs if d["kind"] == "Deployment"}
        critical = [prefix + suffix for suffix in ("-api", "-web", "-worker-owner" if prefix.endswith("welcome") else "-worker")]
        for name in critical:
            assert deployments[name]["spec"]["template"]["spec"]["priorityClassName"] == "gramly-business-critical"
        worker = deployments[critical[-1]]["spec"]["template"]["spec"]["containers"][0]
        assert worker["resources"]["requests"]["cpu"] == "200m"
    for name in ("gramly-welcome-worker-view", "gramly-welcome-worker-bulk"):
        deployment = next(d for d in hello if d["kind"] == "Deployment" and d["metadata"]["name"] == name)
        assert deployment["spec"]["template"]["spec"]["priorityClassName"] == "gramly-background"
    postgres = next(d for d in partners if d["kind"] == "Cluster")
    assert postgres["spec"]["priorityClassName"] == "gramly-business-critical"
    assert postgres["spec"]["postgresql"]["synchronous"]["dataDurability"] == "required"
    assert postgres["spec"]["storage"]["size"] == "20Gi"
    quota = next(d for d in partners if d["kind"] == "ResourceQuota")
    assert quota["spec"]["hard"]["requests.storage"] == "40Gi"


def test_common_slo_records_keep_products_and_roles_separate_without_filling_missing_data() -> None:
    docs = render("infra/kubernetes/apps/observability")
    rules = next(d for d in docs if d["kind"] == "PrometheusRule" and d["metadata"]["name"] == "gramly-product-slo")
    entries = rules["spec"]["groups"][0]["rules"]
    for record in ("gramly:response_bucket:rate5m", "gramly:response_samples:increase5m"):
        assert {(r["labels"]["product"], r["labels"]["role"]) for r in entries if r.get("record") == record} == {
            (product, role) for product in ("hello", "partners") for role in ("webhook", "owner", "urgent")
        }
    assert all("or vector(0)" not in r["expr"] for r in entries)
    heartbeat = next(r["expr"] for r in entries if r.get("alert") == "GramlyPartnersLoopStalled")
    assert "max(" not in heartbeat and "sum(" not in heartbeat
    dashboard = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "gramly-product-dashboard")
    content = json.loads(dashboard["data"]["gramly-products.json"])
    assert "sample" in content["description"]
    assert len({panel["id"] for panel in content["panels"]}) == len(content["panels"])
