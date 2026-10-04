from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_delivery_keda_splits_urgent_interactive_and_bulk_queues() -> None:
    manifest = (
        REPO_ROOT / "infra/kubernetes/base/welcome-autoscaling/workers.yaml"
    ).read_text(encoding="utf-8")

    for table in (
        "delivery_operation",
        "greeting_delivery",
        "join_request",
        "join_request_activation",
    ):
        assert f"FROM {table}" in manifest
    assert "metadata: {name: gramly-welcome-worker-interactive" in manifest
    assert "SELECT CEIL(COUNT(*)::numeric / 25) FROM client_message" in manifest
    assert "metadata: {name: gramly-welcome-worker-bulk" in manifest
    assert "FROM broadcast_recipient" in manifest
    assert "FROM rotation_recommendation" in manifest
    assert "operation.depends_on_operation_id IS NULL OR dependency.status = 'sent'" not in manifest
    assert "operation.due_at <= NOW()" in manifest
    assert "SUM(pending)::numeric / 25" in manifest
    assert "minReplicaCount: 2" in manifest
    assert "maxReplicaCount: 40" not in manifest
    assert "maxReplicaCount: 20" not in manifest
    assert "maxReplicaCount: 4" in manifest
    assert "maxReplicaCount: 1" in manifest
    assert "fallback: {failureThreshold: 3, replicas: 2}" in manifest
    assert "WHERE bot_id IS NOT NULL AND pending_count > 0" in manifest

    alerts = (
        REPO_ROOT / "infra/kubernetes/apps/observability/gramly-welcome-alerts.yaml"
    ).read_text(encoding="utf-8")
    assert "GramlyWelcomeDeliveryScheduleLag" in alerts
    assert "GramlyWelcomeDeliveryBacklogAtCapacity" in alerts
    assert "GramlyWelcomeJoinRequestWindowExpired" in alerts


def test_expiring_greetings_are_claimed_before_broadcasts() -> None:
    worker = (
        REPO_ROOT / "services/welcome/src/gramly_welcome/workers/delivery.py"
    ).read_text(encoding="utf-8")
    delivery = (
        REPO_ROOT / "services/welcome/src/gramly_welcome/flow_delivery.py"
    ).read_text(encoding="utf-8")

    serve = next(node for node in ast.parse(worker).body if isinstance(node, ast.AsyncFunctionDef) and node.name == "serve")
    queues = next(node.value for node in serve.body if isinstance(node, ast.AnnAssign)
                  and isinstance(node.target, ast.Name) and node.target.id == "queues")
    assert isinstance(queues, ast.List)
    models = [item.elts[1].id for item in queues.elts if isinstance(item, ast.Tuple) and isinstance(item.elts[1], ast.Name)]
    assert models.index("DeliveryOperation") < models.index("BroadcastRecipient")
    assert "FlowDelivery.target_expires_at.asc().nulls_last()" in delivery
    assert 'case((FlowDelivery.target_expires_at.is_not(None), 0), else_=1)' in delivery
