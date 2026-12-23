"""Scoped v1 credentials, one-use request signatures and rate windows."""

from alembic import op

revision = "0007_api_credentials"
down_revision = "0006_hidden_at"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
    CREATE TABLE ag_credentials(
      digest text PRIMARY KEY,tenant text NOT NULL,role text NOT NULL CHECK(role IN ('user','agent','merchant','admin')),
      subject text NOT NULL,expires bigint NOT NULL,public_key text,disabled boolean NOT NULL DEFAULT false,
      window_start bigint NOT NULL DEFAULT 0,hits int NOT NULL DEFAULT 0,
      UNIQUE(tenant,role,subject),CHECK(role!='agent' OR public_key IS NOT NULL));
    CREATE TABLE ag_nonce(digest text,nonce text,expires bigint NOT NULL,PRIMARY KEY(digest,nonce));
    CREATE INDEX ag_nonce_exp ON ag_nonce(expires);
    """)


def downgrade():
    op.execute("DROP TABLE ag_nonce,ag_credentials")
