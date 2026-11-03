"""Finite synthetic query-plan rehearsal, never a capacity or production SLO test.

Resets only gramly_partners_plans_test on the task-owned localhost cluster.
Run with release services/partners/src on PYTHONPATH. Measured queries are READ ONLY;
retention SELECTs omit DELETE and row-lock overhead and do not measure cleanup writes.
"""
import argparse
import asyncio
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit

from gramly_partners import models
from gramly_partners.config import Settings
from gramly_partners.db import build_engine
from gramly_partners.models import InboxEvent, Outbox, utcnow
from sqlalchemy import and_, func, or_, select, text, union_all

DATABASE = "gramly_partners_plans_test"
PGDATA = Path("/private/tmp/gramly-partners-pg-20261102")
ROOT = Path(__file__).resolve().parents[2]
HISTORY_ROWS = 100_000
ACTIVE_ROWS = 24


def guarded_url(value):
    try:
        parts = urlsplit(value)
        valid = (parts.scheme == "postgresql+asyncpg" and parts.hostname == "127.0.0.1"
                 and parts.port == 55439 and parts.username == "partners_test"
                 and parts.path == "/" + DATABASE and not parts.query and not parts.fragment)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Refusing target: use only the dedicated localhost:55439 Partners plans test database")
    return value


def queries(now):
    result = {}
    for name, model in (("inbox", InboxEvent), ("outbox", Outbox)):
        result[name + "_active"] = (
            select(model.status, func.count(), func.min(model.due_at)).where(
                model.status.in_(("pending", "processing"))).group_by(model.status),
            {f"partners_{name}_claim"},
        )
    result["inbox_retention"] = (
        select(InboxEvent.id).where(InboxEvent.status == "done", InboxEvent.finished_at < now - timedelta(days=180),
            InboxEvent.lease_token.is_(None), InboxEvent.lease_until.is_(None))
            .order_by(InboxEvent.finished_at, InboxEvent.id).limit(1000),
        {"partners_inbox_retention"},
    )
    common = (Outbox.lease_token.is_(None), Outbox.lease_until.is_(None))
    cutoff = now - timedelta(days=30)
    sent = select(Outbox.id).where(Outbox.status == "sent", Outbox.sent_at < cutoff, *common).order_by(
        Outbox.sent_at, Outbox.id).limit(1000).subquery()
    cancelled = select(Outbox.id).where(Outbox.status == "cancelled", Outbox.created_at < cutoff, *common).order_by(
        Outbox.created_at, Outbox.id).limit(1000).subquery()
    bounded = union_all(select(sent.c.id), select(cancelled.c.id)).subquery()
    safe = or_(and_(Outbox.status == "sent", Outbox.sent_at < cutoff),
               and_(Outbox.status == "cancelled", Outbox.created_at < cutoff))
    result["outbox_retention"] = (
        select(Outbox.id).where(Outbox.id.in_(select(bounded.c.id)), safe, *common).order_by(Outbox.id).limit(1000),
        {"partners_outbox_sent_retention", "partners_outbox_cancelled_retention"},
    )
    return result


def plan_nodes(node):
    yield node
    for child in node.get("Plans", []):
        yield from plan_nodes(child)


async def verify_database(connection):
    name = await connection.scalar(text("SELECT current_database()"))
    directory = await connection.scalar(text("SHOW data_directory"))
    mode = await connection.scalar(text("SHOW plan_cache_mode"))
    role = await connection.scalar(text("SELECT current_user"))
    if name != DATABASE or Path(directory).resolve() != PGDATA.resolve() or role != "partners_test":
        raise ValueError("Refusing database mutation: target is not the exact task-owned plans database/cluster/role")
    if mode != "force_custom_plan":
        raise RuntimeError("Project build_engine did not apply plan_cache_mode=force_custom_plan")
    return mode


async def rehearse(url):
    url = guarded_url(url)
    if not Path(models.__file__).resolve().is_relative_to(ROOT / "services/partners/src"):
        raise ValueError("PYTHONPATH must resolve to this release checkout's Partners source")
    settings = Settings(database_url=url, database_pool_size=2)
    engine = build_engine(settings)
    try:
        async with engine.begin() as connection:
            await verify_database(connection)
            await connection.execute(text("DROP SCHEMA public CASCADE"))
            await connection.execute(text("CREATE SCHEMA public"))
    finally:
        await engine.dispose()
    env = {**os.environ, "PARTNERS_DATABASE_URL": url, "PYTHONPATH": str(ROOT / "services/partners/src")}
    migration = await asyncio.to_thread(subprocess.run,
        [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT / "services/partners",
        env=env, capture_output=True, text=True, timeout=30)
    if migration.returncode:
        raise RuntimeError("Isolated migration failed: " + migration.stdout + migration.stderr)
    engine = build_engine(settings)
    try:
        started = perf_counter()
        async with engine.begin() as connection:
            mode = await verify_database(connection)
            await connection.execute(text("""INSERT INTO partners_inbox_event
                (source_key,update_id,payload_ciphertext,status,attempts,due_at,created_at,finished_at)
                SELECT 'plan-history',n,'synthetic','done',0,now()-interval '200 days',
                       now()-interval '200 days',now()-interval '200 days'+n*interval '1 second'
                FROM generate_series(1,:rows) n"""), {"rows": HISTORY_ROWS})
            await connection.execute(text("""INSERT INTO partners_outbox
                (chat_id,method,payload_ciphertext,status,attempts,due_at,created_at,sent_at)
                SELECT 303,'sendMessage','synthetic','sent',0,now()-interval '45 days',
                       now()-interval '45 days',now()-interval '45 days'+n*interval '1 second'
                FROM generate_series(1,:rows) n"""), {"rows": HISTORY_ROWS})
            await connection.execute(text("""INSERT INTO partners_outbox
                (chat_id,method,payload_ciphertext,status,attempts,due_at,created_at)
                SELECT 303,'sendMessage','synthetic','cancelled',0,now()-interval '45 days',
                       now()-interval '45 days'+n*interval '1 second' FROM generate_series(1,2000) n"""))
            await connection.execute(text("""INSERT INTO partners_inbox_event
                (source_key,update_id,payload_ciphertext,status,attempts,due_at,created_at,lease_token,lease_until)
                SELECT 'plan-ready',n,'synthetic',CASE WHEN n<=12 THEN 'pending' ELSE 'processing' END,
                       0,now(),now(),CASE WHEN n>12 THEN 'synthetic-lease' END,
                       CASE WHEN n>12 THEN now()+interval '1 minute' END
                FROM generate_series(1,:rows) n"""), {"rows": ACTIVE_ROWS})
            await connection.execute(text("""INSERT INTO partners_outbox
                (chat_id,method,payload_ciphertext,status,attempts,due_at,created_at,lease_token,lease_until)
                SELECT 303,'sendMessage','synthetic',CASE WHEN n<=12 THEN 'pending' ELSE 'processing' END,
                       0,now(),now(),CASE WHEN n>12 THEN 'synthetic-lease' END,
                       CASE WHEN n>12 THEN now()+interval '1 minute' END
                FROM generate_series(1,:rows) n"""), {"rows": ACTIVE_ROWS})
        seed_ms = (perf_counter() - started) * 1000
        async with engine.connect() as connection:
            connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
            for table in ("partners_inbox_event", "partners_outbox"):
                await connection.execute(text(f"VACUUM (ANALYZE) {table}"))
        report = {"scope": "synthetic finite query plans; not load, peak capacity, SLO or deletion-write proof",
                  "database": DATABASE, "plan_cache_mode": mode, "seed_ms": round(seed_ms, 3),
                  "seed_counts": {"inbox_done": HISTORY_ROWS, "outbox_sent": HISTORY_ROWS,
                                  "outbox_cancelled": 2000, "active_per_queue": ACTIVE_ROWS}, "queries": {}}
        async with engine.connect() as connection, connection.begin():
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            await connection.execute(text("SET LOCAL statement_timeout = '2s'"))
            report["measurement_transaction_read_only"] = await connection.scalar(text("SHOW transaction_read_only"))
            for name, (query, expected_indexes) in queries(utcnow()).items():
                compiled = query.compile(dialect=connection.dialect, compile_kwargs={"render_postcompile": True})
                parameters = tuple(compiled.params[key] for key in compiled.positiontup)
                plan = (await connection.exec_driver_sql(
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + str(compiled), parameters)).scalar_one()[0]
                nodes = list(plan_nodes(plan["Plan"]))
                indexes = {node["Index Name"] for node in nodes if "Index Name" in node}
                history_scan = any(node["Node Type"] == "Seq Scan" and node.get("Relation Name") in {
                    "partners_inbox_event", "partners_outbox"} for node in nodes)
                rows = (await connection.execute(query)).all()
                expected_count = 2 if name.endswith("_active") else 1000
                counts = {row[0]: row[1] for row in rows} if name.endswith("_active") else None
                passed = (expected_indexes <= indexes and not history_scan and len(rows) == expected_count
                          and plan["Execution Time"] < 2000
                          and (counts is None or counts == {"pending": 12, "processing": 12}))
                report["queries"][name] = {"passed": passed, "indexes": sorted(indexes),
                    "expected_indexes": sorted(expected_indexes), "history_sequential_scan": history_scan,
                    "returned_rows": len(rows), "active_counts": counts,
                    "planning_ms": plan["Planning Time"], "execution_ms": plan["Execution Time"], "explain": plan}
            # Full cohort counts validate only the synthetic fixture, after all measured plans.
            report["observed_cohorts"] = {}
            for name, model in (("inbox", InboxEvent), ("outbox", Outbox)):
                report["observed_cohorts"][name] = dict((await connection.execute(
                    select(model.status, func.count()).group_by(model.status))).all())
        expected_cohorts = {"inbox": {"done": HISTORY_ROWS, "pending": 12, "processing": 12},
                            "outbox": {"sent": HISTORY_ROWS, "cancelled": 2000, "pending": 12, "processing": 12}}
        report["passed"] = (report["measurement_transaction_read_only"] == "on"
                            and report["observed_cohorts"] == expected_cohorts
                            and all(item["passed"] for item in report["queries"].values()))
        return report
    finally:
        await engine.dispose()


def self_check():
    good = "postgresql+asyncpg://partners_test@127.0.0.1:55439/" + DATABASE
    assert guarded_url(good) == good
    for bad in (good.replace("127.0.0.1", "example.test"), good.replace("55439", "5432"),
                good.replace(DATABASE, "gramly_partners_test"), good + "?host=example.test",
                good.replace("partners_test@", "postgres@"), ""):
        try:
            guarded_url(bad)
        except ValueError:
            continue
        raise AssertionError("Unsafe target accepted")
    tree = {"Node Type": "Aggregate", "Plans": [{"Node Type": "Index Scan", "Index Name": "fixture"}]}
    assert len(list(plan_nodes(tree))) == 2
    assert set(queries(utcnow())) == {"inbox_active", "outbox_active", "inbox_retention", "outbox_retention"}
    print("Target guards and finite plan-walker self-check passed; no database contacted")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", default=os.environ.get("PARTNERS_PLANS_TEST_DATABASE_URL", ""))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args()
    if args.self_check:
        self_check()
        return
    report = asyncio.run(asyncio.wait_for(rehearse(args.database_url), timeout=120))
    serialized = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(serialized)
        print(json.dumps({"passed": report["passed"], "output": str(args.output),
                          "execution_ms": {name: item["execution_ms"] for name, item in report["queries"].items()}}))
    else:
        print(serialized)
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
