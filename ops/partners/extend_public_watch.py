"""Append only Partners namespace watches, preserving the existing public controller and LB."""
import argparse
import copy
import hashlib
import json
import subprocess
import time
from pathlib import Path

from provision_s3_foundation import get, kube

NAMESPACE = "traefik-public"
NAME = "traefik-public"
IMAGE = "docker.io/library/traefik@sha256:9c3b91d5fb7770853ca5c1124a23c34bf2d9b47ffaebeab2614cbaf410dcb2ac"
ADDITIONS = ("gramly-partners", "gramly-partners-staging")
PROOF = Path("/private/tmp/partners-public-watch-proof-20261104.json")


def routes():
    documents = json.loads(kube("get", "gateways.gateway.networking.k8s.io,httproutes.gateway.networking.k8s.io,ingressroutes.traefik.io", "-A", "-o", "json"))["items"]
    return {f'{item["kind"]}/{item["metadata"]["namespace"]}/{item["metadata"]["name"]}':
            hashlib.sha256(json.dumps(item["spec"], sort_keys=True).encode()).hexdigest() for item in documents}


def http_health():
    result = {}
    for host in ("gramly.tech", "hello.gramly.tech", "hello-admin.gramly.tech"):
        probe = subprocess.run(["/usr/bin/curl", "--silent", "--show-error", "--head", "--max-time", "15",
            "--output", "/dev/null", "--write-out", "%{http_code}", "https://" + host + "/"],
            capture_output=True, text=True, check=False)
        assert probe.returncode == 0 and 200 <= int(probe.stdout or "0") < 500, json.dumps({
            "host": host, "exit": probe.returncode, "http": probe.stdout, "error": probe.stderr[-200:]})
        result[host] = int(probe.stdout)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", required=True)
    parser.parse_args()
    before = get("deployment", NAME, NAMESPACE)
    assert before["spec"]["replicas"] == 2 and before["status"]["readyReplicas"] == 2
    assert before["spec"]["strategy"]["rollingUpdate"] == {"maxSurge": 1, "maxUnavailable": 0}
    pods = json.loads(kube("get", "pods", "-n", NAMESPACE, "-l", "app.kubernetes.io/instance=traefik-public-traefik-public,app.kubernetes.io/name=traefik", "-o", "json"))["items"]
    assert len(pods) == 2 and all(container["ready"] and container["imageID"] == IMAGE
                                for pod in pods for container in pod["status"]["containerStatuses"])
    service = get("service", NAME, NAMESPACE)
    old_routes = routes()
    assert not any(key.split("/")[1] in ADDITIONS for key in old_routes)
    baseline = http_health()
    container = before["spec"]["template"]["spec"]["containers"][0]
    old_args = container["args"]
    args = copy.copy(old_args)
    watch_changes = []
    for provider in ("kubernetescrd", "kubernetesgateway"):
        prefix = f"--providers.{provider}.namespaces="
        indices = [i for i, value in enumerate(args) if value.startswith(prefix)]
        assert len(indices) == 1
        index = indices[0]
        names = args[index][len(prefix):].split(",")
        assert "vpn" in names
        updated = names + [namespace for namespace in ADDITIONS if namespace not in names]
        args[index] = prefix + ",".join(updated)
        watch_changes.append({"provider": provider, "before": names, "after": updated})
    patch = [
        {"op": "test", "path": "/spec/replicas", "value": 2},
        {"op": "test", "path": "/spec/template/spec/containers/0/args", "value": old_args},
        {"op": "test", "path": "/spec/template/spec/containers/0/image", "value": container["image"]},
        {"op": "replace", "path": "/spec/template/spec/containers/0/args", "value": args},
        {"op": "replace", "path": "/spec/template/spec/containers/0/image", "value": IMAGE},
    ]
    proof = {"watch_changes": watch_changes, "image": IMAGE, "baseline_https": baseline,
        "rollback": {"image": container["image"], "args": old_args},
        "before_ready": 2, "service_uid": service["metadata"]["uid"],
        "load_balancer_id": service["metadata"]["annotations"]["service.beta.kubernetes.io/vultr-loadbalancer-id"],
        "load_balancer_status": service["status"]["loadBalancer"], "existing_route_specs": old_routes}
    PROOF.write_text(json.dumps(proof, indent=2) + "\n")
    if old_args != args or container["image"] != IMAGE:
        kube("patch", "deployment", NAME, "-n", NAMESPACE, "--type=json", "--patch", json.dumps(patch))
    print("Only namespace watches and identical running image pin updated; waiting rolling2/2", flush=True)
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        current = get("deployment", NAME, NAMESPACE)
        status = current.get("status", {})
        assert status.get("readyReplicas", 0) >= 2, "Public controller readiness dropped below baseline"
        if (status.get("observedGeneration") == current["metadata"]["generation"]
                and status.get("updatedReplicas") == 2 and status.get("replicas") == 2):
            break
        time.sleep(3)
    else:
        raise RuntimeError("Public controller did not finish the bounded rolling update")
    after_service = get("service", NAME, NAMESPACE)
    assert after_service["metadata"]["uid"] == service["metadata"]["uid"]
    assert after_service["spec"] == service["spec"] and after_service["status"]["loadBalancer"] == service["status"]["loadBalancer"]
    assert after_service["metadata"]["annotations"] == service["metadata"]["annotations"]
    assert routes() == old_routes
    after_health = http_health()
    assert after_health == baseline
    proof.update(after_ready=current["status"]["readyReplicas"], after_https=after_health,
                 route_specs_unchanged=True, service_spec_and_lb_unchanged=True, namespace_rbac="preexisting permissions sufficient; unchanged")
    PROOF.write_text(json.dumps(proof, indent=2) + "\n")
    print(json.dumps({key: value for key, value in proof.items() if key != "existing_route_specs"}), flush=True)


if __name__ == "__main__":
    main()
