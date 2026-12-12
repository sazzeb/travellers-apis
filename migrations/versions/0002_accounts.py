"""Traveler accounts, provider identities and revocable sessions."""
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    op.execute("""CREATE TABLE traveler (
        id uuid PRIMARY KEY, email text NOT NULL UNIQUE, display_name text,
        password_hash text)""")
    op.execute("""CREATE TABLE traveler_identity (
        provider text NOT NULL, subject text NOT NULL, traveler_id uuid NOT NULL REFERENCES traveler,
        PRIMARY KEY(provider, subject))""")
    op.execute("""CREATE TABLE traveler_session (
        digest bytea PRIMARY KEY, traveler_id uuid NOT NULL REFERENCES traveler,
        expires_at timestamptz NOT NULL)""")
    op.execute("""CREATE TABLE traveler_challenge (
        digest bytea PRIMARY KEY, purpose text NOT NULL, payload jsonb NOT NULL,
        expires_at timestamptz NOT NULL)""")
    op.execute("""CREATE TABLE traveler_passkey (
        credential_id bytea PRIMARY KEY, traveler_id uuid NOT NULL REFERENCES traveler,
        public_key bytea NOT NULL, counter bigint NOT NULL)""")
    op.execute("""CREATE TABLE traveler_limit (
        bucket text PRIMARY KEY, hits integer NOT NULL, expires_at timestamptz NOT NULL)""")
    for table in ("traveler_session", "traveler_challenge", "traveler_limit"):
        op.execute(f"CREATE INDEX {table}_expiry ON {table}(expires_at)")


def downgrade():
    for table in ("traveler_limit", "traveler_passkey", "traveler_challenge", "traveler_session",
                  "traveler_identity", "traveler"):
        op.drop_table(table)
