from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome.audience import verify_subscribe_token
from gramly_welcome.flow_delivery import compile_preview_operations
from gramly_welcome.models import (
    ContentAttachment,
    ContentFlow,
    ContentFlowVersion,
    ContentKeyboard,
    ContentKeyboardButton,
    ContentStep,
    ManagedBot,
    Owner,
)


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")
async def test_compilation_reads_are_bounded_and_keep_step_media_and_button_order() -> None:
    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        statements.append(statement)

    try:
        async with sessions() as session:
            suffix = uuid.uuid4().int % 1_000_000_000
            owner = Owner(telegram_id=-suffix)
            session.add(owner)
            await session.flush()
            bot = ManagedBot(owner_id=owner.id, public_id=uuid.uuid4(), telegram_id=-suffix,
                             username="batch_test", display_name="Batch", token_ciphertext="test",
                             webhook_secret="test", path_secret="batch-secret")
            session.add(bot)
            await session.flush()
            flow = ContentFlow(bot_id=bot.id, name="Batch", kind="welcome", assignment_mode="all")
            session.add(flow)
            await session.flush()
            version = ContentFlowVersion(flow_id=flow.id, version=1, status="published",
                                         author_telegram_id=owner.telegram_id)
            session.add(version)
            await session.flush()
            steps = [ContentStep(version_id=version.id, position=i,
                                 payload={"type": "text", "text": f"Step {i}"}) for i in range(20)]
            session.add_all(steps)
            await session.flush()
            empty = ContentKeyboard(step_id=steps[1].id, kind="inline", settings={"empty": True})
            keyboard = ContentKeyboard(step_id=steps[3].id, kind="inline", settings={"test": True})
            session.add_all([empty, keyboard])
            await session.flush()
            session.add_all([
                ContentAttachment(step_id=steps[2].id, position=i, media_type="photo",
                                  storage_key=f"media-{i}", payload={"caption": f"Photo {i}"})
                for i in (1, 0)
            ])
            session.add_all([
                ContentKeyboardButton(keyboard_id=keyboard.id, row=2, position=0,
                                      text="Subscribe", action_type="subscribe", value="", style="success"),
                ContentKeyboardButton(keyboard_id=keyboard.id, row=0, position=1,
                                      text="Second", action_type="url", value="https://gramly.tech/2"),
                ContentKeyboardButton(keyboard_id=keyboard.id, row=0, position=0,
                                      text="First", action_type="url", value="https://gramly.tech/1", style="danger"),
            ])
            await session.flush()
            event.listen(engine.sync_engine, "before_cursor_execute", record)
            single = await compile_preview_operations(session, steps[:1])
            single_reads = len(statements)
            statements.clear()
            compiled = await compile_preview_operations(session, steps)
            assert len(statements) == single_reads == 2
            assert len(compiled) == 20
            assert compiled[0] == single[0]
            assert compiled[1].payload["keyboard"] == {"kind": "inline", "settings": {"empty": True}, "rows": []}
            assert [item["storage_key"] for item in compiled[2].media] == ["media-0", "media-1"]
            assert [item["payload"]["caption"] for item in compiled[2].media] == ["Photo 0", "Photo 1"]
            rows = compiled[3].payload["keyboard"]["rows"]
            assert [button["text"] for button in rows[0]] == ["First", "Second"]
            assert rows[0][0]["style"] == "danger" and rows[1] == []
            assert rows[2][0]["action_type"] == "url" and rows[2][0]["style"] == "success"
            token = rows[2][0]["value"].split("start=", 1)[1]
            assert verify_subscribe_token(token, bot.path_secret) == (steps[3].id, 0)
            assert compiled[4].payload["text"] == "Step 4" and "keyboard" not in compiled[4].payload
            event.remove(engine.sync_engine, "before_cursor_execute", record)
            await session.rollback()
    finally:
        if event.contains(engine.sync_engine, "before_cursor_execute", record):
            event.remove(engine.sync_engine, "before_cursor_execute", record)
        await engine.dispose()
