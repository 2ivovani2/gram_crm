from gramly_welcome.maintenance import healthy_measurements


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
