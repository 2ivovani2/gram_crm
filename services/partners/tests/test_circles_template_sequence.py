import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text

from gramly_partners.circles_campaign_models import CampaignTemplate
from gramly_partners.circles_campaigns import seed_templates

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('last,called,highest,next_id', [(1, True, 12, 13), (40, True, 16, 41), (12, False, 12, 13)])
async def test_legacy_template_ids_are_preserved_and_counter_never_rewinds(app, last, called, highest, next_id):
    async with app.state.sessions() as session, session.begin():
        session.add_all(CampaignTemplate(id=i, kind='task', message=f'Existing {i}', enabled=True)
                        for i in range(1, highest+1))
        await session.flush()
        await session.execute(text("SELECT setval('circles_campaign_template_id_seq', :last, :called)"), {'last': last, 'called': called})
        before = list((await session.execute(select(CampaignTemplate.id, CampaignTemplate.message))).all())
        await apply(session)
        assert (await session.execute(select(CampaignTemplate.id, CampaignTemplate.message))).all() == before
        assert await session.scalar(text("SELECT nextval('circles_campaign_template_id_seq')")) == next_id


async def test_new_promotion_template_cannot_occupy_reserved_notice_ids(app):
    async with app.state.sessions() as session, session.begin():
        await session.execute(text("SELECT setval('circles_campaign_template_id_seq', 1, false)"))
        await apply(session)
        template = CampaignTemplate(kind='promotion', message='Promotion', enabled=True)
        session.add(template)
        await session.flush()
        assert template.id == 13
        session.add_all(CampaignTemplate(**row) for row in seed_templates())
        await session.flush()
        assert (await session.get(CampaignTemplate, 13)).kind == 'promotion'
        assert await session.scalar(text("SELECT start_value FROM pg_sequences WHERE schemaname='public' AND sequencename='circles_campaign_template_id_seq'")) == 13


async def apply(session):
    path = Path(__file__).parents[1] / 'alembic/versions/0031_circles_template_sequence.py'
    spec = importlib.util.spec_from_file_location('sequence_repair_migration', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def run(connection):
        with Operations.context(MigrationContext.configure(connection)):
            module.upgrade()
    await (await session.connection()).run_sync(run)
