"""Replace untouched test-only seed copy after the buyer flow becomes available."""
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout='2s'")
    op.execute("""UPDATE partners_program SET
        description='Каталог комплектов, покупки и выдача в вашем Telegram-боте.', revision=revision+1
        WHERE slug='circles' AND description='Закрытый тестовый контур. Покупательские сценарии пока недоступны.'""")
    op.execute("""UPDATE partners_faq SET
        answer='Stars и Crypto Pay подтверждаются платёжными провайдерами. Доступность способов оплаты зависит от настроек сервиса. Рублёвые операции пока работают в тестовом режиме.',
        revision=revision+1 WHERE question='Настоящие ли платежи?'
        AND answer='Сейчас доступны только тестовые продажи и выплаты. Реальные переводы не выполняются.'""")


def downgrade():
    raise RuntimeError("Use a compatible application rollback; preserve operator-edited product text")
