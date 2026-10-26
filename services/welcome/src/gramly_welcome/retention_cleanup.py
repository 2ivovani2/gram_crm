"""Archive terminal receipts and counts in the caller's bounded transaction."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Integer, bindparam, delete, exists, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

HISTORY_DAYS = 3
FLOW_SCAN_LIMIT = 500

TERMINAL_FLOW = "('completed','partial','failed','cancelled','unreachable')"
TERMINAL_OP = "('sent','failed','cancelled')"

# Leaves are removed first: a dependency's RESTRICT FK never cascades over work.
OPERATIONS = f"""
WITH scanned AS MATERIALIZED (
 SELECT f.id,coalesce(f.completed_at,f.created_at) AS finished_at
 FROM flow_delivery f WHERE f.status IN {TERMINAL_FLOW}
 AND coalesce(f.completed_at,f.created_at)<:cutoff
 AND (coalesce(f.completed_at,f.created_at),f.id)>(:after_at,:after_id)
 ORDER BY coalesce(f.completed_at,f.created_at),f.id LIMIT :scan_limit
), candidates AS MATERIALIZED (
 SELECT o.id FROM scanned s JOIN flow_delivery f ON f.id=s.id
 JOIN delivery_operation o ON o.flow_delivery_id=f.id
 WHERE pg_try_advisory_xact_lock(hashtextextended('flow:'||f.bot_id::text||':'||f.event_key,0))
 AND f.completed_at IS NOT NULL
 AND o.status IN {TERMINAL_OP}
 AND NOT EXISTS(SELECT 1 FROM delivery_operation live WHERE live.flow_delivery_id=f.id
                AND (live.status NOT IN {TERMINAL_OP} OR live.due_at>:now))
 AND NOT EXISTS(SELECT 1 FROM delivery_operation uncertain WHERE uncertain.flow_delivery_id=f.id
                AND uncertain.error IN ('telegram_temporary_error','internal_error','uncertain','sending_uncertain'))
 AND NOT EXISTS(SELECT 1 FROM ad_impression a WHERE a.flow_delivery_id=f.id AND a.status='scheduled')
 AND NOT EXISTS(SELECT 1 FROM delivery_operation child WHERE child.depends_on_operation_id=o.id)
 AND NOT EXISTS(SELECT 1 FROM delivery_job j WHERE j.source_kind='delivery_operation' AND j.source_id=o.id
                AND (j.status NOT IN ('completed','failed','cancelled') OR j.due_at>:now
                     OR j.error_code IN ('telegram_temporary_error','internal_error','uncertain','sending_uncertain')))
 AND pg_try_advisory_xact_lock(hashtextextended('job:delivery_operation:'||o.id::text,0))
 ORDER BY o.id LIMIT :limit FOR UPDATE OF o SKIP LOCKED
), marked AS (
 UPDATE flow_delivery SET retention_expired_window=true WHERE id IN (
 SELECT o.flow_delivery_id FROM delivery_operation o JOIN candidates c ON c.id=o.id
 WHERE o.error='join_request_window_expired') RETURNING id
), removed AS (
 DELETE FROM delivery_operation o USING candidates c WHERE o.id=c.id
 AND (SELECT count(*) FROM marked)>=0
 RETURNING o.flow_delivery_id,o.status
), counts AS (
 SELECT f.bot_id,coalesce(f.channel_id,0) AS channel_id,f.version_id,timezone('Europe/Minsk',f.created_at)::date AS day,
        r.status,count(*) AS count FROM removed r JOIN flow_delivery f ON f.id=r.flow_delivery_id GROUP BY 1,2,3,4,5
), saved AS (
 INSERT INTO delivery_operation_history_daily(bot_id,channel_id,version_id,day,status,count)
 SELECT bot_id,channel_id,version_id,day,status,count FROM counts
 ON CONFLICT(bot_id,channel_id,version_id,day,status) DO UPDATE
 SET count=delivery_operation_history_daily.count+excluded.count RETURNING 1
)
SELECT (SELECT count(*) FROM removed) AS removed,
 (SELECT count(*) FROM scanned) AS scanned,
 (SELECT finished_at FROM scanned ORDER BY finished_at DESC,id DESC LIMIT 1) AS last_at,
 (SELECT id FROM scanned ORDER BY finished_at DESC,id DESC LIMIT 1) AS last_id
"""

# OFFSET 0 keeps child probes index-only while FOR UPDATE locks the parent flows.
FLOWS = f"""
WITH scanned AS MATERIALIZED (
 SELECT f.id,coalesce(f.completed_at,f.created_at) AS finished_at
 FROM flow_delivery f WHERE f.status IN {TERMINAL_FLOW}
 AND coalesce(f.completed_at,f.created_at)<:cutoff
 AND (coalesce(f.completed_at,f.created_at),f.id)>(:after_at,:after_id)
 ORDER BY coalesce(f.completed_at,f.created_at),f.id LIMIT :scan_limit
), candidates AS MATERIALIZED (
 SELECT f.id FROM scanned s JOIN flow_delivery f ON f.id=s.id WHERE f.status IN {TERMINAL_FLOW}
 AND f.completed_at IS NOT NULL
 AND coalesce(f.completed_at,f.created_at)<:cutoff
 AND NOT EXISTS(SELECT 1 FROM delivery_operation o WHERE o.flow_delivery_id=f.id OFFSET 0)
 AND NOT EXISTS(SELECT 1 FROM ad_impression a WHERE a.flow_delivery_id=f.id AND a.status='scheduled')
 AND NOT EXISTS(SELECT 1 FROM join_request j WHERE j.welcome_delivery_id=f.id AND j.status IN ('pending','scheduled','processing','retry'))
 AND NOT EXISTS(SELECT 1 FROM join_request_activation a WHERE a.delivery_id=f.id AND a.status IN ('pending','processing','sent'))
 ORDER BY coalesce(f.completed_at,f.created_at),f.id LIMIT :limit FOR UPDATE OF f SKIP LOCKED
), weighted AS (
 SELECT c.id,1+(SELECT count(*) FROM ad_impression a WHERE a.flow_delivery_id=c.id)
 +(SELECT count(*) FROM join_request j WHERE j.welcome_delivery_id=c.id)
 +(SELECT count(*) FROM join_request_activation a WHERE a.delivery_id=c.id)
 +(SELECT count(*) FROM departure_event d WHERE d.farewell_delivery_id=c.id) AS cost FROM candidates c
), bounded AS (
 SELECT id FROM (SELECT id,sum(cost) OVER(ORDER BY id) AS cost FROM weighted) costs WHERE cost<=:budget
), removed AS (
 DELETE FROM flow_delivery f USING bounded b WHERE f.id=b.id
 AND pg_try_advisory_xact_lock(hashtextextended('flow:'||f.bot_id::text||':'||f.event_key,0))
 RETURNING f.id,f.bot_id,f.channel_id,f.version_id,f.event_key,f.status,f.created_at,f.retention_expired_window
), receipts AS (
 INSERT INTO flow_receipt(bot_id,event_key,source_id,expires_at)
 SELECT bot_id,event_key,id,:expires FROM removed
 ON CONFLICT(bot_id,event_key) DO UPDATE SET expires_at=greatest(flow_receipt.expires_at,excluded.expires_at)
 RETURNING 1
), counts AS (
 SELECT r.bot_id,coalesce(r.channel_id,0) AS channel_id,r.version_id,timezone('Europe/Minsk',r.created_at)::date AS day,r.status,count(*) AS count,
 f.kind,count(*) FILTER(WHERE r.retention_expired_window) AS expired_window_count
 FROM removed r JOIN content_flow_version v ON v.id=r.version_id JOIN content_flow f ON f.id=v.flow_id GROUP BY 1,2,3,4,5,7
), saved AS (
 INSERT INTO delivery_history_daily(bot_id,channel_id,version_id,day,status,count,kind,expired_window_count)
 SELECT bot_id,channel_id,version_id,day,status,count,kind,expired_window_count FROM counts
 ON CONFLICT(bot_id,channel_id,version_id,day,status) DO UPDATE SET count=delivery_history_daily.count+excluded.count,
 expired_window_count=delivery_history_daily.expired_window_count+excluded.expired_window_count RETURNING 1
)
SELECT (SELECT coalesce(sum(cost),0) FROM weighted WHERE id IN (SELECT id FROM removed)) AS removed,
 (SELECT count(*) FROM scanned) AS scanned,
 (SELECT finished_at FROM scanned ORDER BY finished_at DESC,id DESC LIMIT 1) AS last_at,
 (SELECT id FROM scanned ORDER BY finished_at DESC,id DESC LIMIT 1) AS last_id
"""

INBOX = """
WITH candidates AS MATERIALIZED (
 SELECT id FROM inbox_event WHERE status='completed' AND processed_at IS NOT NULL
 AND coalesce(processed_at,received_at)<:cutoff
 ORDER BY coalesce(processed_at,received_at),id LIMIT :limit FOR UPDATE SKIP LOCKED
), removed AS (
 DELETE FROM inbox_event e USING candidates c WHERE e.id=c.id
 AND pg_try_advisory_xact_lock(hashtextextended('inbox:'||e.source_key||':'||e.update_id::text,0))
 RETURNING e.source_key,e.update_id
), saved AS (
 INSERT INTO inbox_receipt(source_key,update_id,expires_at) SELECT source_key,update_id,:expires FROM removed
 ON CONFLICT(source_key,update_id) DO UPDATE SET expires_at=greatest(inbox_receipt.expires_at,excluded.expires_at) RETURNING 1
)
SELECT count(*) FROM removed
"""

# Keep active, uncertain and future source work, including status disagreements.
# Fence keyed probes so the planner cannot hash the entire source history.
JOB_SOURCE_SAFE = "CASE source_kind " + " ".join(
    f"WHEN '{table}' THEN NOT EXISTS(SELECT 1 FROM {table} source WHERE source.id=delivery_job.source_id "
    f"AND (source.status NOT IN {terminal} OR source.due_at>:now "
    "OR source.error IN ('telegram_temporary_error','internal_error','uncertain','sending_uncertain')) OFFSET 0)"
    for table, terminal in (
        ("delivery_operation", TERMINAL_OP),
        ("greeting_delivery", TERMINAL_OP),
        ("join_request_activation", "('granted','expired','failed','approved_without_activation')"),
        ("client_message", TERMINAL_OP),
        ("broadcast_recipient", TERMINAL_OP),
        ("rotation_recommendation", "('sent','failed','unreachable','ineligible')"),
    )
) + " ELSE false END"

JOBS = f"""
WITH scanned AS MATERIALIZED (
 SELECT id,updated_at FROM delivery_job
 WHERE status IN ('completed','failed','cancelled') AND updated_at<:cutoff
 AND (updated_at,id)>(:after_at,:after_id)
 ORDER BY updated_at,id LIMIT :scan_limit
), candidates AS MATERIALIZED (
 SELECT delivery_job.id FROM delivery_job JOIN scanned s ON s.id=delivery_job.id
 WHERE status IN ('completed','failed','cancelled') AND delivery_job.updated_at<:cutoff
 AND due_at<=:now AND next_attempt_at<=:now
 AND error_code NOT IN ('telegram_temporary_error','internal_error','uncertain','sending_uncertain')
 AND ({JOB_SOURCE_SAFE})
 ORDER BY delivery_job.updated_at,delivery_job.id LIMIT :limit FOR UPDATE OF delivery_job SKIP LOCKED
), removed AS (
 DELETE FROM delivery_job j USING candidates c WHERE j.id=c.id
 AND pg_try_advisory_xact_lock(hashtextextended('job:'||j.source_kind||':'||j.source_id::text,0))
 RETURNING j.dedupe_key,j.source_kind,j.source_id
), saved AS (
 INSERT INTO job_receipt(dedupe_key,source_kind,source_id,expires_at) SELECT dedupe_key,source_kind,source_id,:expires FROM removed
 ON CONFLICT(dedupe_key) DO UPDATE SET expires_at=greatest(job_receipt.expires_at,excluded.expires_at) RETURNING 1
)
SELECT (SELECT count(*) FROM removed) AS removed,
 (SELECT count(*) FROM scanned) AS scanned,
 (SELECT updated_at FROM scanned ORDER BY updated_at DESC,id DESC LIMIT 1) AS last_at,
 (SELECT id FROM scanned ORDER BY updated_at DESC,id DESC LIMIT 1) AS last_id
"""

JOB_HISTORY = """
WITH candidates AS MATERIALIZED (
 SELECT h.tableoid AS partition,h.ctid AS row_id FROM delivery_job_history h
 WHERE h.status IN ('completed','failed','cancelled') AND h.finished_at<:cutoff
 AND NOT EXISTS(SELECT 1 FROM delivery_job j WHERE j.source_kind=h.source_kind AND j.source_id=h.source_id
                AND j.status NOT IN ('completed','failed','cancelled'))
 ORDER BY h.finished_at,h.id LIMIT :limit FOR UPDATE OF h SKIP LOCKED
), removed AS (
 DELETE FROM delivery_job_history h USING candidates c WHERE h.tableoid=c.partition AND h.ctid=c.row_id
 AND pg_try_advisory_xact_lock(hashtextextended('job:'||h.source_kind||':'||h.source_id::text,0))
 RETURNING h.source_kind,h.source_id
), saved AS (
 INSERT INTO job_receipt(dedupe_key,source_kind,source_id,expires_at)
 SELECT DISTINCT source_kind||':'||source_id::text,source_kind,source_id,CAST(:expires AS timestamptz) FROM removed
 ON CONFLICT(dedupe_key) DO UPDATE SET expires_at=greatest(job_receipt.expires_at,excluded.expires_at) RETURNING 1
)
SELECT count(*) FROM removed
"""


async def archive_batch(session: AsyncSession, category: str, now: datetime, *, limit: int = 1000,
    progress: dict[str, Any] | None = None,
) -> int:
    statement = {
        "operations": OPERATIONS,
        "flows": FLOWS,
        "inbox": INBOX,
        "jobs": JOBS,
        "job_history": JOB_HISTORY,
    }[category]
    # Each operation can also clear one terminal ad pointer. Both count toward the cap.
    size = min(limit // 2, 250) if category == "operations" else limit
    if category == "inbox":
        size = min(size, 250)
    elif category == "flows":
        size = min(size, 100)
    query = text(statement)
    if category in {"operations", "flows", "jobs"}:
        query = query.bindparams(bindparam("scan_limit", type_=Integer, literal_execute=True))
    if category == "flows":
        # Generic plans must see the small candidate cap instead of guessing 10% of all flows.
        query = query.bindparams(bindparam("limit", type_=Integer, literal_execute=True))
    parameters: dict[str, Any] = {
        "limit": size,
        "budget": limit,
        "now": now,
        "cutoff": now - timedelta(days=HISTORY_DAYS),
        "expires": max(now, datetime.now(UTC)) + timedelta(days=180),
    }
    if category in {"operations", "flows", "jobs"}:
        cursor = progress or {}
        parameters.update({
            # Backoff must shrink dependency probes too, not just returned operations.
            "scan_limit": min(FLOW_SCAN_LIMIT, max(50, size * 2)) if category == "operations" else FLOW_SCAN_LIMIT,
            "after_at": datetime.fromisoformat(cursor["after_at"]) if cursor.get("after_at")
            else datetime(1970, 1, 1, tzinfo=UTC),
            "after_id": int(cursor.get("after_id", 0)),
        })
        row = (await session.execute(query, parameters)).mappings().one()
        if progress is not None and category in {"operations", "flows"} and row["removed"]:
            # Drain a productive window before skipping its remaining eligible rows.
            progress["last_scanned"] = row["scanned"]
        elif progress is not None:
            # Advancing past protected chains cannot strand them: the next sweep revisits them.
            progress.update({
                "after_at": row["last_at"].isoformat() if row["last_at"] else None,
                "after_id": row["last_id"] or 0,
                "passes": int(cursor.get("passes", 0)) + int(row["scanned"] == 0),
                "last_scanned": row["scanned"],
            })
        return int(row["removed"]) * (2 if category == "operations" else 1)
    return int(await session.scalar(query, parameters) or 0)



async def prune_contacts(
    session: AsyncSession, now: datetime, key: str, *, limit: int = 1000,
    progress: dict[str, Any] | None = None,
) -> int:
    from .models import Base, Contact, ManagedBot
    from .retention_stats import register_contacts

    # Select eligibility before row locks so FK probes can remain index-only.
    dependencies = [
        ~exists(select(1).where(column == Contact.id))
        for table in Base.metadata.tables.values()
        for column in table.columns
        if any(foreign.target_fullname == "contact.id" for foreign in column.foreign_keys)
    ]
    rights = (
        ~Contact.bot_started,
        Contact.personal_dialog_started_at.is_(None),
        Contact.consent_status == "none",
        Contact.consented_at.is_(None),
        Contact.unsubscribed_at.is_(None),
        Contact.last_seen_at < now - timedelta(days=HISTORY_DAYS),
        # Weekly owner activity still deduplicates these contacts across bots.
        Contact.first_seen_at < now - timedelta(days=7),
    )
    cursor = dict(progress or {})
    after_at = datetime.fromisoformat(cursor["after_at"]) if cursor.get("after_at") else datetime(1970, 1, 1, tzinfo=UTC)
    # Bound the index walk before weekly/FK eligibility probes, including protected prefixes.
    scanned = (await session.execute(
        select(Contact.id, Contact.last_seen_at)
        .where(*rights[:-1], tuple_(Contact.last_seen_at, Contact.id) > (after_at, int(cursor.get("after_id", 0))))
        .order_by(Contact.last_seen_at, Contact.id).limit(FLOW_SCAN_LIMIT)
    )).all()
    if progress is not None:
        progress.update(after_at=scanned[-1].last_seen_at.isoformat() if scanned else None,
                        after_id=scanned[-1].id if scanned else 0,
                        last_scanned=len(scanned), passes=int(cursor.get("passes", 0)) + int(not scanned))
    if not scanned:
        return 0
    eligible = (
        select(Contact.id)
        .where(Contact.id.in_([row.id for row in scanned]), *rights, *dependencies)
        .order_by(Contact.last_seen_at, Contact.id)
        # Bound row-lock/heap work as well as index-only eligibility probes.
        .limit(min(limit, 50))
        .cte("eligible_contacts")
        .prefix_with("MATERIALIZED")
    )
    contacts = list(
        (
            await session.execute(
                select(Contact, ManagedBot.telegram_id)
                .join(ManagedBot, ManagedBot.id == Contact.bot_id)
                .join(eligible, eligible.c.id == Contact.id)
                # Recheck mutable personal rights on the rows actually locked.
                .where(*rights)
                .order_by(Contact.last_seen_at, Contact.id)
                .with_for_update(of=Contact, skip_locked=True)
            )
        ).all()
    )
    if not contacts:
        return 0
    await register_contacts(
        session, [(bot_id, contact.telegram_id, contact.first_seen_at) for contact, bot_id in contacts], key
    )
    result = await session.execute(
        delete(Contact).where(
            Contact.id.in_([contact.id for contact, _ in contacts]), *rights, *dependencies
        )
    )
    affected = int(getattr(result, "rowcount", 0) or 0)
    if affected and progress is not None:
        progress.update(after_at=cursor.get("after_at"), after_id=cursor.get("after_id", 0))
    return affected


# These rows have no useful payload after their TTL. Referenced records are
# pruned child-first; old rotation impressions and completed captcha proofs stay.
TERMINAL_REFERENCES = {
    "join_request_activation": "status IN ('expired','granted','failed','approved_without_activation') AND expires_at<:cutoff AND coalesce(granted_at,sent_at,expires_at)<:cutoff AND error NOT IN ('telegram_temporary_error','internal_error','uncertain','sending_uncertain')",
    "join_request": "status IN ('approved','joined','failed') AND coalesce(processed_at,created_at)<:cutoff AND error NOT IN ('telegram_temporary_error','internal_error','uncertain','sending_uncertain') AND welcome_delivery_id IS NULL AND NOT EXISTS(SELECT 1 FROM join_request_activation a WHERE a.join_request_id=r.id)",
    "client_message": "status IN ('sent','failed','cancelled') AND coalesce(sent_at,due_at)<:cutoff AND error NOT IN ('telegram_temporary_error','internal_error','uncertain','sending_uncertain')",
    "greeting_delivery": "status IN ('sent','failed','cancelled') AND coalesce(sent_at,created_at)<:cutoff AND error NOT IN ('telegram_temporary_error','internal_error','uncertain','sending_uncertain')",
    "subscriber_challenge": "status IN ('pending','expired','failed') AND expires_at<:cutoff",
    "rotation_recommendation": "status IN ('sent','failed','unreachable','ineligible') AND coalesce(sent_at,created_at)<:cutoff AND error NOT IN ('telegram_temporary_error','internal_error','uncertain','sending_uncertain') AND NOT EXISTS(SELECT 1 FROM rotation_impression i WHERE i.recommendation_id=r.id)",
    "departure_event": "occurred_at<:cutoff AND farewell_delivery_id IS NULL AND NOT EXISTS(SELECT 1 FROM rotation_recommendation q WHERE q.departure_id=r.id)",
    "channel_membership": "status='left' AND left_at<:cutoff AND NOT EXISTS(SELECT 1 FROM departure_event d WHERE d.contact_id=r.contact_id AND d.channel_id=r.channel_id OFFSET 0)",
}


async def prune_terminal(
    session: AsyncSession, category: str, now: datetime, *, limit: int = 1000,
    progress: dict[str, Any] | None = None,
) -> int:
    # Keep cumulative FK/scheduler-trigger work within the existing SQL budget.
    # This smaller unit mitigates timeouts; it does not diagnose their cause.
    if category in {"join_request", "channel_membership", "departure_event"}:
        limit = min(limit, 250)
    condition = TERMINAL_REFERENCES[category]
    if category in {"join_request_activation", "join_request", "client_message", "greeting_delivery", "rotation_recommendation"}:
        condition += " AND (r.due_at IS NULL OR r.due_at<=:now)"
    # Preserve source/job disagreements; cleanup cannot decide uncertain work.
    job = " AND NOT EXISTS(SELECT 1 FROM delivery_job j WHERE j.source_kind=:category AND j.source_id=r.id AND j.status NOT IN ('completed','failed','cancelled') OFFSET 0)"
    returning = "r.id"
    archival = ""
    lock = ""
    if category in {"greeting_delivery", "join_request"}:
        returning += ",r.bot_id,r.created_at,r.status"
        archival = """, saved AS (
          INSERT INTO legacy_history_daily(bot_id,source_kind,day,status,count)
          SELECT bot_id,:category,timezone('Europe/Minsk',created_at)::date,status,count(*)
          FROM removed GROUP BY bot_id,timezone('Europe/Minsk',created_at)::date,status
          ON CONFLICT(bot_id,source_kind,day,status) DO UPDATE
          SET count=legacy_history_daily.count+excluded.count RETURNING 1
        )"""
    if category == "greeting_delivery":
        returning += ",r.event_key"
        lock = " AND pg_try_advisory_xact_lock(hashtextextended('flow:'||r.bot_id::text||':'||r.event_key,0))"
        archival += """, receipts AS (
          INSERT INTO flow_receipt(bot_id,event_key,source_id,expires_at)
          SELECT bot_id,event_key,id,:expires FROM removed
          ON CONFLICT(bot_id,event_key) DO UPDATE
          SET expires_at=greatest(flow_receipt.expires_at,excluded.expires_at) RETURNING 1
        )"""
    parameters: dict[str, Any] = {
        "category": category, "now": now, "cutoff": now - timedelta(days=HISTORY_DAYS),
        "expires": max(now, datetime.now(UTC)) + timedelta(days=180), "limit": limit,
    }
    scanned = ""
    source = f"{category} r"
    result = "SELECT count(*) FROM removed"
    if category in {"channel_membership", "departure_event"}:
        # Bound dependency probes before locking; revisit protected rows on the next pass.
        scanned = f"""scanned AS MATERIALIZED (
          SELECT id FROM {category} WHERE {"status='left' AND left_at" if category == "channel_membership" else "occurred_at"}<:cutoff
          AND id>:after_id ORDER BY id LIMIT :scan_limit
        ), """
        source += " JOIN scanned s ON s.id=r.id"
        parameters.update(after_id=(progress or {}).get("after_id", 0), scan_limit=FLOW_SCAN_LIMIT)
        result = """SELECT (SELECT count(*) FROM removed) AS removed,
          (SELECT max(id) FROM scanned) AS last_id,(SELECT count(*) FROM scanned) AS scanned"""
    sql = f"""WITH {scanned}candidates AS MATERIALIZED (
      SELECT r.id FROM {source} WHERE {condition}{job} ORDER BY r.id LIMIT :limit FOR UPDATE OF r SKIP LOCKED
    ), removed AS (DELETE FROM {category} r USING candidates c WHERE r.id=c.id{lock} RETURNING {returning}){archival}
    {result}"""
    if category in {"channel_membership", "departure_event"}:
        row = (await session.execute(text(sql), parameters)).mappings().one()
        if progress is not None:
            progress.update(after_id=row["last_id"] or 0, last_scanned=row["scanned"],
                            passes=int(progress.get("passes", 0)) + int(row["scanned"] == 0))
        return int(row["removed"])
    return int(await session.scalar(text(sql), parameters) or 0)



async def detach_contact_ads(
    session: AsyncSession, now: datetime, *, limit: int = 1000,
    progress: dict[str, Any] | None = None,
) -> int:
    row = (await session.execute(
            text("""WITH scanned AS MATERIALIZED (
      SELECT id FROM ad_impression WHERE id>:after_id ORDER BY id LIMIT :scan_limit
    ), candidates AS MATERIALIZED (
      SELECT a.id FROM scanned s JOIN ad_impression a ON a.id=s.id JOIN contact c ON c.id=a.contact_id
      WHERE a.status IN ('sent','failed','cancelled') AND a.selected_at<:cutoff
      AND NOT c.bot_started AND c.personal_dialog_started_at IS NULL AND c.consent_status='none'
      AND c.consented_at IS NULL AND c.unsubscribed_at IS NULL AND c.last_seen_at<:cutoff
      AND c.first_seen_at<:weekly_cutoff
      ORDER BY a.id LIMIT :limit FOR UPDATE OF a SKIP LOCKED
    ), cleared AS (UPDATE ad_impression a SET contact_id=NULL FROM candidates c WHERE a.id=c.id RETURNING a.id)
    SELECT (SELECT count(*) FROM cleared) AS removed,
      (SELECT max(id) FROM scanned) AS last_id,(SELECT count(*) FROM scanned) AS scanned"""),
            {"cutoff": now - timedelta(days=HISTORY_DAYS), "weekly_cutoff": now - timedelta(days=7),
             "limit": limit, "after_id": (progress or {}).get("after_id", 0), "scan_limit": FLOW_SCAN_LIMIT},
        )).mappings().one()
    if progress is not None:
        progress.update(after_id=row["last_id"] or 0, last_scanned=row["scanned"],
                        passes=int(progress.get("passes", 0)) + int(row["scanned"] == 0))
    return int(row["removed"])


async def prune_execution_states(session: AsyncSession, now: datetime, *, limit: int = 250) -> int:
    # Active timers/executions keep their contact FK; inactive state has no useful payload after 72h.
    result = await session.scalar(text("""
        WITH candidates AS MATERIALIZED (
          SELECT s.bot_id,s.contact_id FROM flow_execution_state s JOIN contact c ON c.id=s.contact_id
          WHERE s.phase IN ('paused','stopped') AND s.active_delivery_id IS NULL AND s.idle_due_at IS NULL
          AND s.last_activity_at<:cutoff
          AND pg_try_advisory_xact_lock(hashtextextended('flow-execution:'||s.bot_id::text||':'||c.telegram_id::text,0))
          ORDER BY s.last_activity_at LIMIT :limit FOR UPDATE OF s SKIP LOCKED
        ), removed AS (
          DELETE FROM flow_execution_state s USING candidates c
          WHERE s.bot_id=c.bot_id AND s.contact_id=c.contact_id RETURNING 1
        ) SELECT count(*) FROM removed
    """), {"cutoff": now-timedelta(days=HISTORY_DAYS), "limit": min(limit, 250)})
    return int(result or 0)
