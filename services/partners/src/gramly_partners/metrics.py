from prometheus_client import Gauge, Histogram

OWNER_RESPONSE = Histogram(
    "partners_owner_response_latency_seconds", "Owner event to confirmed screen delivery", ["status"],
    buckets=(.05, .1, .25, .5, 1, 2, 3, 5, 10, 30, 60),
)
LOOP_HEARTBEAT = Gauge("partners_worker_loop_heartbeat_seconds", "Last worker lane progress", ["role"])
DELIVERY_LAG = Histogram(
    "partners_delivery_schedule_lag_seconds", "Required video delivery confirmation after scheduled time", ["status"],
    buckets=(.1, .25, .5, 1, 2, 3, 5, 10, 30, 60, 120, 300),
)
