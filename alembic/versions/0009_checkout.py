"""Merchant trust registry, payment journal and per-tenant audit chain."""

from alembic import op

revision = "0009_checkout"
down_revision = "0008_mandate_terms"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
    CREATE TABLE ag_shops(tenant text,id text,config text NOT NULL,PRIMARY KEY(tenant,id));
    CREATE TABLE ag_tx(
      id text PRIMARY KEY,tenant text NOT NULL,merchant text NOT NULL,agent text NOT NULL,
      mid text NOT NULL REFERENCES ag_mandates(id), checkout_id text NOT NULL,checkout text NOT NULL,
      quote text NOT NULL,amount bigint NOT NULL CHECK(amount>0),currency text NOT NULL,payee text NOT NULL,
      expires bigint NOT NULL,grant_jwt text NOT NULL,state text NOT NULL,provider text NOT NULL,
      order_id text NOT NULL DEFAULT '',provider_id text NOT NULL DEFAULT '',receipt text NOT NULL DEFAULT '',
      approval text NOT NULL DEFAULT '',updated bigint NOT NULL,ledger_ref text NOT NULL DEFAULT '',
      UNIQUE(tenant,merchant,checkout_id));
    CREATE INDEX ag_budget ON ag_tx(mid,state);
    CREATE UNIQUE INDEX ag_capture ON ag_tx(provider,provider_id) WHERE provider_id!='';
    CREATE UNIQUE INDEX ag_orders ON ag_tx(provider,order_id) WHERE order_id!='';
    CREATE TABLE ag_audit(tenant text,seq bigint,event text NOT NULL,tag text NOT NULL,PRIMARY KEY(tenant,seq));
    CREATE FUNCTION ag_protect() RETURNS trigger AS $$ BEGIN RAISE EXCEPTION 'append only'; END $$ LANGUAGE plpgsql;
    CREATE TRIGGER ag_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON ag_audit FOR EACH STATEMENT EXECUTE FUNCTION ag_protect();
    """)


def downgrade():
    op.execute("DROP TABLE ag_audit,ag_tx,ag_shops; DROP FUNCTION ag_protect()")
