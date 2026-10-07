import os

import httpx
import pytest

from gramly_welcome.maintenance import healthy_measurements, replication_metrics_age_query


def test_no_traffic_is_absent_and_diagnostics_are_required() -> None:
    values: dict[str, float | None] = {
        "queue_age": 0,
        "replication_streaming": 1,
        "replication_lag_seconds": 0.007508,
        "replication_lag_bytes": 0,
        "replication_metrics_age": 30,
        **{"diagnostics_age_" + kind: 5 for kind in ("active", "delivery", "terminal", "view")},
    }
    assert healthy_measurements(values)
    assert healthy_measurements({**values, "owner_p95": None})
    assert not healthy_measurements({**values, "webhook_p99": 0.251})
    assert not healthy_measurements({**values, "greeting_p99": 15.1})
    assert not healthy_measurements({**values, "diagnostics_age_view": 601})
    assert not healthy_measurements(
        {key: value for key, value in values.items() if key != "diagnostics_age_delivery"}
    )
    assert not healthy_measurements({**values, "queue_age": None})
    assert not healthy_measurements({**values, "replication_streaming": 0})
    assert not healthy_measurements({**values, "replication_lag_seconds": 5.01})
    assert not healthy_measurements({**values, "replication_lag_bytes": 16 * 1024 * 1024 + 1})
    assert not healthy_measurements({**values, "replication_metrics_age": 60.01})
    for name in (
        "replication_streaming",
        "replication_lag_seconds",
        "replication_lag_bytes",
        "replication_metrics_age",
    ):
        assert not healthy_measurements({key: value for key, value in values.items() if key != name})
        assert not healthy_measurements({**values, name: None})
        assert not healthy_measurements({**values, name: float("nan")})


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("WELCOME_TEST_PROMETHEUS_URL"), reason="Read-only Prometheus required")
async def test_replication_freshness_keeps_three_original_sample_ages() -> None:
    cluster = 'namespace="gramly-crm",job="gramly-crm/gramly-crm-postgres"'
    query = replication_metrics_age_query(cluster)
    offsets = {
        "cnpg_pg_replication_streaming_replicas": 15,
        "cnpg_pg_stat_replication_replay_lag_seconds": 45,
        "cnpg_pg_stat_replication_replay_diff_bytes": 75,
    }
    # Old original samples must remain old; labelling before timestamp would
    # falsely turn each age into zero. All metric families share exporter labels.
    for metric, seconds in offsets.items():
        query = query.replace(f"{metric}{{{cluster}}}", f"{metric}{{{cluster}}} offset {seconds}s")
    async with httpx.AsyncClient(base_url=os.environ["WELCOME_TEST_PROMETHEUS_URL"], timeout=5) as client:
        response = await client.get("/api/v1/query", params={"query": query[4:-1]})
        response.raise_for_status()
        payload = response.json()
        assert payload["status"] == "success"
        ages = {row["metric"]["cnpg_measurement"]: float(row["value"][1])
                for row in payload["data"]["result"]}
        assert ages.keys() == offsets.keys()
        for metric, seconds in offsets.items():
            assert seconds <= ages[metric] < seconds + 60
        assert ages[next(reversed(offsets))] > 60
        response = await client.get("/api/v1/query", params={"query": query})
        response.raise_for_status()
        maximum = float(response.json()["data"]["result"][0]["value"][1])
        assert maximum >= 75
        assert max(ages.values()) <= maximum < max(ages.values()) + 5
