"""Track inactivity separately from the absolute session deadline."""
from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade():
    op.execute("""ALTER TABLE traveler_session
        ADD COLUMN last_seen_at timestamptz NOT NULL DEFAULT now()""")
    op.execute("CREATE INDEX traveler_session_owner ON traveler_session(traveler_id)")


def downgrade():
    op.execute("DROP INDEX traveler_session_owner")
    op.execute("ALTER TABLE traveler_session DROP COLUMN last_seen_at")
