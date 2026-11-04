"""Reflect Crypto Pay-only checkout in untouched default FAQ."""
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout='2s'")
    op.execute("""UPDATE partners_faq SET
        answer='Платежи Crypto Pay подтверждаются платёжным провайдером. Доступность оплаты зависит от настроек сервиса. Рублёвые операции пока работают в тестовом режиме.',
        revision=revision+1 WHERE question='Настоящие ли платежи?'
        AND answer='Stars и Crypto Pay подтверждаются платёжными провайдерами. Доступность способов оплаты зависит от настроек сервиса. Рублёвые операции пока работают в тестовом режиме.'""")


def downgrade():
    raise RuntimeError("Use a compatible application rollback; preserve operator-edited FAQ")
