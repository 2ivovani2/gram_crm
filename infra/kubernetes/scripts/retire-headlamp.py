#!/usr/bin/env python3
"""Inventory first; narrowly remove retired Headlamp without changing shared services."""

import argparse
import json
import os
import subprocess
from pathlib import Path

CONTEXT = "admin@vke-79dd127e-498c-4250-a75a-eb8f85778d0b"
BASE_REVISION = "65be9df1bb907cd912058f33528b21f3c0cc42a4"
HOST = "cluster.gramly.tech"
CALLBACK = f"https://{HOST}/oauth2/callback"
GRAFANA = "https://grafana.gramly.tech/login/generic_oauth"
OBJECTS = [
    ("traefik-public", "gateway", "gramly-public-access"),
    ("traefik-private", "gateway", "gramly-infrastructure"),
    ("traefik-public", "httproute", "redirect-http-to-https"),
    ("observability", "httproute", "headlamp"),
    ("observability", "networkpolicy", "headlamp-require-oidc-proxy"),
    ("", "clusterrolebinding", "headlamp-admin"),
    ("", "clusterrole", "gramly-headlamp-readonly"),
    ("traefik-public", "certificate", "cluster-gramly-tech"),
]


def run(args, data=None):
    result = subprocess.run(
        args, input=data, text=True, capture_output=True, check=False
    )
    if result.returncode:
        # Never echo command output: kubectl/Helm may include credentials on failures.
        raise RuntimeError(f"{args[0]} failed (exit {result.returncode})")
    return result.stdout


def kube(*args, namespace="", data=None):
    return run(["kubectl", *(["-n", namespace] if namespace else []), *args], data)


def get(namespace, kind, name):
    raw = kube(
        "get", kind, name, "--ignore-not-found", "-o", "json", namespace=namespace
    )
    return json.loads(raw) if raw.strip() else None


def sso(operation="read", expected=None, desired=None):
    # Only metadata, redirect URLs and display names; no OAuth credentials are read.
    payload = json.dumps(
        {"operation": operation, "expected": expected, "desired": desired}
    )
    code = """import json,sys
from django.db import transaction
from authentik.core.models import Application
from authentik.providers.oauth2.models import OAuth2Provider
from authentik.events.models import Event,EventAction
q=json.loads(sys.stdin.read())
with transaction.atomic():
 applications=Application.objects.only("pk","provider_id","name","meta_description"); providers=OAuth2Provider.objects.only("pk","_redirect_uris")
 if q["operation"]=="write":
  applications=applications.select_for_update();providers=providers.select_for_update()
 a=applications.get(slug="observability")
 p=providers.get(pk=a.provider_id)
 current={"application_id":str(a.pk),"provider_id":p.pk,"application_name":a.name,"description":a.meta_description,"redirects":p._redirect_uris}
 if q["operation"]=="write":
  if current!=q["expected"]:raise RuntimeError("SSO metadata changed; refusing stale removal")
  desired=q["desired"]
  p._redirect_uris=desired["redirects"];p.save(update_fields=["_redirect_uris"])
  Event.new(EventAction.MODEL_UPDATED,app="authentik.providers.oauth2",model={"pk":str(p.pk),"model":"oauth2provider"},operator="gramly-headlamp-retirement",changed_fields=["redirect_uris"],previous_redirects=current["redirects"],redirect_uris=desired["redirects"]).save()
  current=desired
 print("GRAMLY_STATE "+json.dumps(current))"""
    raw = kube(
        "exec",
        "--stdin",
        "deployment/authentik-server",
        "-c",
        "server",
        "--",
        "ak",
        "shell",
        "-c",
        code,
        namespace="identity",
        data=payload,
    )
    return json.loads(
        next(
            line.removeprefix("GRAMLY_STATE ")
            for line in raw.splitlines()
            if line.startswith("GRAMLY_STATE ")
        )
    )


def retired_sso(before):
    after = dict(before)
    # Authentik stores the original redirect objects as a JSON list. Keep all other entries.
    redirects = before["redirects"]
    if not isinstance(redirects, list):
        raise TypeError("Unexpected Authentik redirect representation")
    assert any(r.get("url") == GRAFANA for r in redirects), (
        "Grafana SSO callback missing"
    )
    after["redirects"] = [r for r in redirects if r.get("url") != CALLBACK]
    return after


def patch_without(object_, field, predicate):
    metadata = object_["metadata"]
    values = object_["spec"][field]
    remaining = [v for v in values if not predicate(v)]
    if remaining == values:
        return
    patch = [
        {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": metadata["resourceVersion"],
        },
        {"op": "test", "path": f"/spec/{field}", "value": values},
        {"op": "replace", "path": f"/spec/{field}", "value": remaining},
    ]
    kube(
        "patch",
        object_["kind"],
        metadata["name"],
        "--type=json",
        "-p",
        json.dumps(patch),
        namespace=metadata.get("namespace", ""),
    )


def verify_inventory(state):
    releases = {r["name"]: r for r in state["releases"]}
    for name, chart in (
        ("headlamp", "headlamp-0.44.0"),
        ("observability-oauth2-proxy", "oauth2-proxy-10.7.0"),
    ):
        if name in releases:
            assert releases[name]["chart"] == chart, (
                "Unexpected Helm chart; review inventory"
            )
    objects = {x["metadata"]["name"]: x for x in state["objects"]}
    route = objects.get("headlamp")
    if route:
        assert route["spec"]["hostnames"] == [HOST]
        assert {
            b["name"] for r in route["spec"]["rules"] for b in r.get("backendRefs", [])
        } == {"observability-oauth2-proxy"}
    binding = objects.get("headlamp-admin")
    if binding:
        assert binding["roleRef"]["name"] == "gramly-headlamp-readonly"
        assert binding["subjects"] == [
            {
                "kind": "ServiceAccount",
                "name": "headlamp-readonly",
                "namespace": "observability",
            }
        ]
    cert = objects.get("cluster-gramly-tech")
    if cert:
        assert cert["spec"]["dnsNames"] == [HOST]
        assert cert["spec"]["secretName"] == "cluster-gramly-tech-tls"
    policy = objects.get("headlamp-require-oidc-proxy")
    if policy:
        assert (
            policy["spec"]["podSelector"]
            .get("matchLabels", {})
            .get("app.kubernetes.io/name")
            == "headlamp"
        ), "Policy became shared"
    retired_sso(state["sso_before"])


def inventory(directory):
    state = {
        "context": CONTEXT,
        "objects": [],
        "releases": json.loads(
            run(["helm", "list", "-n", "observability", "-o", "json"])
        ),
        "sso_before": sso(),
    }
    for namespace, kind, name in OBJECTS:
        value = get(namespace, kind, name)
        if value:
            state["objects"].append(value)
    bindings = json.loads(kube("get", "clusterrolebindings", "-o", "json"))["items"]
    bindings += json.loads(kube("get", "rolebindings", "-A", "-o", "json"))["items"]
    assert all(
        b["kind"] == "ClusterRoleBinding" and b["metadata"]["name"] == "headlamp-admin"
        for b in bindings
        if b["roleRef"]["kind"] == "ClusterRole"
        and b["roleRef"]["name"] == "gramly-headlamp-readonly"
    ), "Role shared by another binding"
    for name in ("headlamp", "observability-oauth2-proxy"):
        workload = get("observability", "deployment", name)
        if workload:
            assert (
                workload["metadata"]
                .get("annotations", {})
                .get("meta.helm.sh/release-name")
                == name
            )
            assert not any(
                "persistentVolumeClaim" in v
                for v in workload["spec"]["template"]["spec"].get("volumes", [])
            ), "Unexpected persistent storage"
    claims = json.loads(kube("get", "pvc", "-o", "json", namespace="observability"))[
        "items"
    ]
    assert not any("headlamp" in c["metadata"]["name"] for c in claims), (
        "Unexpected Headlamp disk; review before deleting"
    )
    verify_inventory(state)
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    os.chmod(directory, 0o700)
    for name in ("headlamp-values.yaml", "oauth2-proxy-values.yaml"):
        value = run(
            [
                "git",
                "show",
                f"{BASE_REVISION}:infra/kubernetes/apps/observability/{name}",
            ]
        )
        (directory / name).write_text(value)
    (directory / "inventory.json").write_text(json.dumps(state, indent=2))
    print(
        json.dumps(
            {
                "inventory": str(directory / "inventory.json"),
                "objects": len(state["objects"]),
                "helm_releases": [
                    r["name"]
                    for r in state["releases"]
                    if r["name"] in {"headlamp", "observability-oauth2-proxy"}
                ],
                "secrets_exported": False,
            }
        )
    )


def apply(directory, state):
    verify_inventory(state)
    # CAS compares every gateway/redirect before editing. It never replaces shared manifests.
    for value in state["objects"]:
        name = value["metadata"]["name"]
        if value["kind"] == "Gateway":
            patch_without(value, "listeners", lambda item: item.get("hostname") == HOST)
        elif name == "redirect-http-to-https":
            patch_without(value, "hostnames", lambda item: item == HOST)
    sso("write", state["sso_before"], retired_sso(state["sso_before"]))
    # External entry is removed before workloads. TLS/cookie secrets remain until finish.
    kube(
        "delete",
        "httproute",
        "headlamp",
        "--ignore-not-found",
        namespace="observability",
    )
    current = {
        r["name"]: r
        for r in json.loads(run(["helm", "list", "-n", "observability", "-o", "json"]))
    }
    for release in state["releases"]:
        if release["name"] not in {"headlamp", "observability-oauth2-proxy"}:
            continue
        assert current.get(release["name"]) == release, (
            "Helm release changed; refresh inventory"
        )
        run(
            [
                "helm",
                "uninstall",
                release["name"],
                "-n",
                "observability",
                "--wait",
                "--timeout",
                "5m",
            ]
        )
    (directory / "applied").touch()
    print(
        "Headlamp detached; verify Grafana/SSO and Hello/View before finish. DNS is managed separately in REG.RU."
    )


def finish(directory):
    assert (directory / "applied").exists(), "Apply has not completed"
    for name in ("headlamp", "observability-oauth2-proxy"):
        assert get("observability", "deployment", name) is None, (
            "Workload still present"
        )
    for namespace, kind, name in OBJECTS[:3]:
        item = get(namespace, kind, name)
        assert HOST not in json.dumps(item["spec"]), (
            "Gateway still references retired hostname"
        )
    assert sso() == retired_sso(
        json.loads((directory / "inventory.json").read_text())["sso_before"]
    )
    gateways = json.loads(kube("get", "gateway", "-A", "-o", "json"))["items"]
    for gateway in gateways:
        for listener in gateway["spec"].get("listeners", []):
            for ref in listener.get("tls", {}).get("certificateRefs", []):
                assert ref.get("name") != "cluster-gramly-tech-tls", (
                    "TLS secret still referenced"
                )
    ingresses = json.loads(kube("get", "ingress", "-A", "-o", "json"))["items"]
    for ingress in ingresses:
        assert all(
            t.get("secretName") != "cluster-gramly-tech-tls"
            for t in ingress["spec"].get("tls", [])
        ), "TLS secret still referenced by Ingress"
    bindings = json.loads(kube("get", "clusterrolebindings", "-o", "json"))["items"]
    bindings += json.loads(kube("get", "rolebindings", "-A", "-o", "json"))["items"]
    assert all(
        b["kind"] == "ClusterRoleBinding" and b["metadata"]["name"] == "headlamp-admin"
        for b in bindings
        if b["roleRef"]["kind"] == "ClusterRole"
        and b["roleRef"]["name"] == "gramly-headlamp-readonly"
    ), "Role became shared"
    for namespace, kind, name in OBJECTS[4:]:
        kube("delete", kind, name, "--ignore-not-found", namespace=namespace)
    # No secret contents are fetched, printed, copied or exported.
    for namespace, name in (
        ("observability", "observability-oauth2-proxy"),
        ("traefik-public", "cluster-gramly-tech-tls"),
        ("traefik-private", "cluster-gramly-tech-tls"),
    ):
        kube("delete", "secret", name, "--ignore-not-found", namespace=namespace)
    (directory / "finished").touch()
    print(
        "Exclusive objects removed; shared Grafana, Prometheus, OIDC credentials and edge preserved."
    )


def rollback(directory, state):
    assert not (directory / "finished").exists(), (
        "Secrets purged: reconstruct through reviewed previous revision instead"
    )
    original_releases = {r["name"]: r for r in state["releases"]}
    current_releases = {
        r["name"]: r
        for r in json.loads(run(["helm", "list", "-n", "observability", "-o", "json"]))
    }
    for name in ("headlamp", "observability-oauth2-proxy"):
        if name in current_releases:
            assert current_releases[name] == original_releases.get(name), (
                "Helm release changed independently; refusing rollback"
            )
    # Compare edited shared objects against precisely the expected removal result.
    for old in state["objects"]:
        if (
            old["kind"] != "Gateway"
            and old["metadata"]["name"] != "redirect-http-to-https"
        ):
            continue
        field = "listeners" if old["kind"] == "Gateway" else "hostnames"
        current = get(
            old["metadata"].get("namespace", ""), old["kind"], old["metadata"]["name"]
        )
        if current["spec"][field] == old["spec"][field]:
            continue  # An interrupted apply may not have touched this object.
        expected = [
            v
            for v in old["spec"][field]
            if (v.get("hostname") if isinstance(v, dict) else v) != HOST
        ]
        patch = [
            {
                "op": "test",
                "path": "/metadata/resourceVersion",
                "value": current["metadata"]["resourceVersion"],
            },
            {"op": "test", "path": f"/spec/{field}", "value": expected},
            {"op": "replace", "path": f"/spec/{field}", "value": old["spec"][field]},
        ]
        kube(
            "patch",
            old["kind"],
            old["metadata"]["name"],
            "--type=json",
            "-p",
            json.dumps(patch),
            namespace=old["metadata"].get("namespace", ""),
        )
    if sso() != state["sso_before"]:
        sso("write", retired_sso(state["sso_before"]), state["sso_before"])
    for old in state["objects"]:
        if old["kind"] not in {"NetworkPolicy", "ClusterRoleBinding", "ClusterRole"}:
            continue
        clean = {k: v for k, v in old.items() if k != "status"}
        clean["metadata"] = {
            k: v
            for k, v in old["metadata"].items()
            if k in {"name", "namespace", "labels", "annotations"}
        }
        kube("apply", "-f", "-", data=json.dumps(clean))
    for name, chart, version, file in (
        (
            "headlamp",
            "https://kubernetes-sigs.github.io/headlamp/",
            "0.44.0",
            "headlamp-values.yaml",
        ),
        (
            "observability-oauth2-proxy",
            "https://oauth2-proxy.github.io/manifests",
            "10.7.0",
            "oauth2-proxy-values.yaml",
        ),
    ):
        if name not in original_releases or name in current_releases:
            continue
        run(
            [
                "helm",
                "upgrade",
                "--install",
                name,
                "headlamp" if name == "headlamp" else "oauth2-proxy",
                "--repo",
                chart,
                "--version",
                version,
                "-n",
                "observability",
                "--values",
                str(directory / file),
                "--wait",
                "--timeout",
                "5m",
            ]
        )
    route = next(
        (
            x
            for x in state["objects"]
            if x["kind"] == "HTTPRoute" and x["metadata"]["name"] == "headlamp"
        ),
        None,
    )
    if route:
        clean = {k: v for k, v in route.items() if k != "status"}
        clean["metadata"] = {"name": "headlamp", "namespace": "observability"}
        kube("apply", "-f", "-", data=json.dumps(clean))
    print("Headlamp rollback completed; recheck shared services.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inventory", "apply", "finish", "rollback"))
    parser.add_argument("--checkpoint", type=Path, required=True)
    args = parser.parse_args()
    assert os.environ.get("KUBECONFIG"), "Set production KUBECONFIG explicitly"
    assert kube("config", "current-context").strip() == CONTEXT, "Wrong cluster context"
    if args.action == "inventory":
        inventory(args.checkpoint)
        return
    state = json.loads((args.checkpoint / "inventory.json").read_text())
    assert state["context"] == CONTEXT
    {
        "apply": lambda: apply(args.checkpoint, state),
        "finish": lambda: finish(args.checkpoint),
        "rollback": lambda: rollback(args.checkpoint, state),
    }[args.action]()


if __name__ == "__main__":
    main()
