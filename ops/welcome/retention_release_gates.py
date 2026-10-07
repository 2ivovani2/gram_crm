"""Operator-only bounded registry proof and explicit history-cleanup gates.

The release operator supplies a verified immutable revision and restore metadata.
This program never calls Telegram or processes delivery queues.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime
from time import monotonic

from gramly_welcome.config import get_settings
from gramly_welcome.db import engine, session_factory
from gramly_welcome.maintenance import cleanup_safe
from gramly_welcome.models import (
    Contact,
    ContactRegistry,
    ContactRegistryState,
    EventLog,
    FeatureFlag,
    ManagedBot,
)
from gramly_welcome.retention_stats import (
    backfill_contact_registry,
    contact_digest,
    registry_ready,
)
from sqlalchemy import select, text

MODE = os.environ["RETENTION_GATE_MODE"]
REVISION = os.environ["RETENTION_GATE_REVISION"]
PROOF = json.loads(os.environ.get("RETENTION_RESTORE_PROOF", "{}"))
assert MODE in {"seed", "verify", "enable", "disable"}
assert len(REVISION) == 40


async def bounds(session):
    await session.execute(text("SET LOCAL statement_timeout='2s'"))
    await session.execute(text("SET LOCAL lock_timeout='1s'"))


async def flag_locked(session):
    flag = await session.get(FeatureFlag, "history_cleanup", with_for_update=True)
    assert flag is not None, "Release flag missing"
    return flag


async def main():
    key = get_settings().contact_registry_hmac_key
    assert MODE == "disable" or len(key.encode()) >= 32, (
        "Stable registry key unavailable"
    )
    started = monotonic()
    summary = {"mode": MODE, "source_revision": REVISION, "batches": 0, "processed": 0}
    if MODE in {"seed", "verify"}:
        for batch in range(100 if MODE == "verify" else 5):
            if monotonic() - started >= 42:
                break
            if MODE == "verify" and batch % 5 == 0:
                try:
                    async with asyncio.timeout(2.5), session_factory() as session, session.begin():
                        await session.execute(text("SET TRANSACTION READ ONLY"))
                        await bounds(session)
                        safe = await cleanup_safe(session)
                except Exception:  # noqa: BLE001 - unavailable guards must fail closed
                    safe = False
                if not safe:
                    async with asyncio.timeout(2.5), session_factory() as session, session.begin():
                        await bounds(session)
                        flag = await flag_locked(session)
                        assert not flag.enabled, "Cleanup must remain disabled during verification"
                        config = dict(flag.config)
                        checkpoint = {**config.get("registry_reconciliation", {}), "complete": False}
                        flag.config = {**config, "registry_verified": False, "registry_reconciliation": checkpoint}
                    summary.update(guard_paused=True, complete=False)
                    break
                if monotonic() - started >= 42:
                    break
            async with (
                asyncio.timeout(2.5),
                session_factory() as session,
                session.begin(),
            ):
                await bounds(session)
                flag = await flag_locked(session)
                assert not flag.enabled, (
                    "Cleanup must remain disabled during initial verification"
                )
                if MODE == "seed":
                    count = await backfill_contact_registry(session, key, limit=1000)
                    state = await session.get(ContactRegistryState, 1)
                    summary["complete"] = bool(state and state.complete)
                else:
                    assert await registry_ready(session, key), (
                        "Registry seed incomplete"
                    )
                    assert (
                        PROOF.get("passed") is True
                        and len(PROOF.get("sha256", "")) == 64
                    )
                    config = dict(flag.config)
                    checkpoint = dict(config.get("registry_reconciliation", {}))
                    state = await session.get(ContactRegistryState, 1)
                    fingerprint = state.key_fingerprint
                    if (
                        checkpoint.get("revision") != REVISION
                        or checkpoint.get("key_fingerprint") != fingerprint
                    ):
                        checkpoint = {
                            "revision": REVISION,
                            "key_fingerprint": fingerprint,
                            "cursor": 0,
                            "checked": 0,
                            "complete": False,
                        }
                    rows = (
                        await session.execute(
                            select(
                                Contact.id, ManagedBot.telegram_id, Contact.telegram_id
                            )
                            .join(ManagedBot, ManagedBot.id == Contact.bot_id)
                            .where(Contact.id > int(checkpoint["cursor"]))
                            .order_by(Contact.id)
                            .limit(1000)
                        )
                    ).all()
                    count = len(rows)
                    if rows:
                        checkpoint["complete"] = False
                        digests = {
                            contact_digest(key, bot, user) for _, bot, user in rows
                        }
                        matched = set(
                            await session.scalars(
                                select(ContactRegistry.digest).where(
                                    ContactRegistry.digest.in_(digests)
                                )
                            )
                        )
                        assert matched == digests, (
                            "Existing contacts absent from compact registry"
                        )
                        checkpoint["cursor"] = rows[-1][0]
                        checkpoint["checked"] = int(checkpoint["checked"]) + count
                        config["registry_verified"] = False
                    else:
                        # One shared snapshot compares each bot, not just the global sum.
                        row = (
                            (
                                await session.execute(
                                    text("""
                        WITH exact AS (SELECT bot_telegram_id,count(*) AS n FROM contact_registry GROUP BY bot_telegram_id),
                        compared AS (SELECT coalesce(e.n,0) AS actual,coalesce(c.registered,0) AS recorded
                          FROM exact e FULL JOIN contact_registry_counter c USING(bot_telegram_id))
                        SELECT coalesce(sum(actual),0) AS registered,
                               count(*) FILTER(WHERE actual<>recorded) AS mismatched_bots FROM compared
                        """)
                                )
                            )
                            .mappings()
                            .one()
                        )
                        assert row["mismatched_bots"] == 0, "Registry counters differ"
                        checkpoint["complete"] = True
                        config.update(
                            registry_verified=True,
                            registry_verified_at=datetime.now(UTC).isoformat(),
                            registry_verified_revision=REVISION,
                            restore_verified=True,
                            restore_proof=PROOF,
                        )
                        summary["registered"] = int(row["registered"])
                        session.add(
                            EventLog(
                                event_type="welcome_admin_mutation",
                                level="security",
                                message="Retention registry and restore proof verified",
                                context={
                                    "operator": "retention_release_gates",
                                    "revision": REVISION,
                                    "checked": checkpoint["checked"],
                                    "restore_proof_sha256": PROOF["sha256"],
                                },
                            )
                        )
                    config["registry_reconciliation"] = checkpoint
                    flag.config = config
                    summary["complete"] = checkpoint["complete"]
                    summary["checked"] = checkpoint["checked"]
                summary["batches"] += 1
                summary["processed"] += count
            if count == 0:
                break
        summary["cleanup_enabled"] = False
    elif MODE == "disable":
        async with asyncio.timeout(2.5), session_factory() as session, session.begin():
            await bounds(session)
            flag = await flag_locked(session)
            flag.enabled = False
            flag.config = {**flag.config, "disabled_at": datetime.now(UTC).isoformat()}
            session.add(
                EventLog(
                    event_type="welcome_admin_mutation",
                    level="security",
                    message="Bounded history cleanup explicitly disabled",
                    context={
                        "operator": "retention_release_gates",
                        "revision": REVISION,
                    },
                )
            )
            summary["cleanup_enabled"] = False
    else:
        async with asyncio.timeout(2.5), session_factory() as session, session.begin():
            await bounds(session)
            flag = await flag_locked(session)
            config = dict(flag.config)
            assert config.get("registry_verified") and config.get("restore_verified"), (
                "Verification gates incomplete"
            )
            assert config.get("registry_verified_revision") == REVISION
            checkpoint = config.get("registry_reconciliation", {})
            assert checkpoint.get("complete") and checkpoint.get("revision") == REVISION
            state = await session.get(ContactRegistryState, 1)
            assert await registry_ready(
                session, key
            ) and state.key_fingerprint == checkpoint.get("key_fingerprint")
            assert await cleanup_safe(session), (
                "Current latency/queues/diagnostics/replication guard is unavailable or unsafe"
            )
            if not flag.enabled:
                flag.enabled = True
                flag.config = {
                    **config,
                    "enabled_at": datetime.now(UTC).isoformat(),
                    "enabled_revision": REVISION,
                }
                session.add(
                    EventLog(
                        event_type="welcome_admin_mutation",
                        level="security",
                        message="Bounded history cleanup explicitly enabled after verification",
                        context={
                            "operator": "retention_release_gates",
                            "revision": REVISION,
                        },
                    )
                )
            summary.update(cleanup_enabled=True, guard_safe=True)
    summary["at"] = datetime.now(UTC).isoformat()
    summary["elapsed_seconds"] = round(monotonic() - started, 3)
    print(json.dumps(summary), flush=True)


async def entry():
    try:
        async with asyncio.timeout(45):
            await main()
    except Exception as exc:  # noqa: BLE001 - suppress DSN/raw SQL in operator output
        print(
            json.dumps(
                {
                    "mode": MODE,
                    "failed": True,
                    "error_type": type(exc).__name__,
                    "at": datetime.now(UTC).isoformat(),
                }
            ),
            flush=True,
        )
        raise SystemExit(1) from None
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(entry())
