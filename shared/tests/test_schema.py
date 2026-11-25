import re

from sqlalchemy import MetaData

from gramly_gateways.runtime import ACTIVE
from gramly_gateways.schema import tables


def test_queue_index_excludes_paid_history_but_keeps_unapplied_payments():
    checkout, _, _ = tables(MetaData())
    index = next(index for index in checkout.indexes if index.name == "ix_gateway_due")
    assert [column.name for column in index.columns] == ["is_test", "due_at", "id"]
    predicate = str(index.dialect_options["postgresql"]["where"])
    assert set(re.findall(r"'([a-z]+)'", predicate)) == set(ACTIVE)
    assert "(status <> 'paid' OR applied_at IS NULL)" in predicate
