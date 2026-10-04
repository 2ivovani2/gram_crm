import json

import pytest

from ops.welcome.isolated_chain_stand import manifests

IMAGE = "pipka2219/gramly-welcome@sha256:" + "a" * 64
NODE = "gramly-cluster-manage-existing"
NAMESPACE = "gramly-hello-load-contract"


def test_stand_has_no_application_credentials_external_access_or_autoscaling() -> None:
    objects = manifests(IMAGE, NODE, NAMESPACE)["items"]
    assert {obj["kind"] for obj in objects} == {"Namespace", "PriorityClass", "NetworkPolicy", "ResourceQuota", "ConfigMap", "Pod"}
    pod = next(obj["spec"] for obj in objects if obj["kind"] == "Pod")
    assert pod["nodeName"] == NODE and pod["automountServiceAccountToken"] is False
    assert pod["activeDeadlineSeconds"] == 5100 and pod["restartPolicy"] == "Never"
    assert "hostNetwork" not in pod and "hostPID" not in pod
    assert pod["securityContext"]["runAsNonRoot"] and pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    assert all(set(volume) <= {"name", "emptyDir", "configMap"} for volume in pod["volumes"])
    assert all(container["securityContext"]["capabilities"] == {"drop": ["ALL"]} for container in pod["containers"])
    assert all(not container["securityContext"]["allowPrivilegeEscalation"] for container in pod["containers"])
    for container in pod["containers"]:
        assert "@sha256:" in container["image"] and "envFrom" not in container
        assert all("valueFrom" not in item for item in container.get("env", []))
    dependencies = {item["name"]: item for item in pod["containers"]}
    assert "listen_addresses=127.0.0.1" in dependencies["postgres"]["args"]
    assert dependencies["valkey"]["args"][:4] == ["--bind", "127.0.0.1", "--port", "15551"]
    assert dependencies["load"]["env"] == [{"name": "WELCOME_DATABASE_URL", "value":
        "postgresql+asyncpg://gramly_test@127.0.0.1:55439/gramly_chain_load_test"}]
    assert "--valkey-pause-mode commands" in dependencies["load"]["command"][2]
    policy = next(obj["spec"] for obj in objects if obj["kind"] == "NetworkPolicy")
    assert policy == {"podSelector": {}, "policyTypes": ["Ingress", "Egress"], "ingress": [], "egress": []}
    quota = next(obj["spec"]["hard"] for obj in objects if obj["kind"] == "ResourceQuota")
    assert quota["persistentvolumeclaims"] == "0" and quota["services"] == "0" and quota["pods"] == "1"
    priority = next(obj for obj in objects if obj["kind"] == "PriorityClass")
    assert priority["value"] < 0 and priority["preemptionPolicy"] == "Never"
    assert "WELCOME_S3_SECRET_ACCESS_KEY" not in json.dumps(pod)


@pytest.mark.parametrize("changes", [
    {"image": "pipka2219/gramly-welcome:latest"},
    {"image": "other/gramly-welcome@sha256:" + "a" * 64},
    {"namespace": "gramly-welcome"}, {"node": "unrequested-new-node"},
    {"seconds": 3601}, {"burst_seconds": 601}, {"seconds": 0},
])
def test_stand_rejects_mutable_images_production_namespace_and_unbounded_work(changes: dict) -> None:
    arguments = {"image": IMAGE, "node": NODE, "namespace": NAMESPACE, **changes}
    with pytest.raises(ValueError):
        manifests(**arguments)
