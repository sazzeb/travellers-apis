"""Opt-in device verification for sign-in."""
from alembic import op

revision = "0011"
down_revision = "0010"


def upgrade():
    # Existing single-factor credentials need explicit opt-in and a recovery code.
    op.execute("ALTER TABLE traveler ADD COLUMN device_recovery_hash bytea")
    op.execute("CREATE INDEX traveler_passkey_owner ON traveler_passkey(traveler_id)")


def downgrade():
    op.execute("DROP INDEX traveler_passkey_owner")
    op.execute("ALTER TABLE traveler DROP COLUMN device_recovery_hash")
