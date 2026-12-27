"""Store the traveler's display preference independently of local trip data."""
from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade():
    # Null lets existing travelers retain their device preference until they choose.
    op.execute("ALTER TABLE traveler ADD COLUMN dark_theme boolean")


def downgrade():
    op.execute("ALTER TABLE traveler DROP COLUMN dark_theme")
