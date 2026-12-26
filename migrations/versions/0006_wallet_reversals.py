"""Exclude reversed or disputed card deposits from available funds."""
from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade():
    op.execute("""ALTER TABLE booking_order ADD COLUMN reversed_cents integer NOT NULL DEFAULT 0
        CHECK (reversed_cents BETWEEN 0 AND amount AND (kind='fund' OR reversed_cents=0))""")


def downgrade():
    op.drop_column("booking_order", "reversed_cents")
