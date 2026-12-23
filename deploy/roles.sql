-- As migration owner, once per dedicated database. Bind guard_app to a runtime login separately.
CREATE ROLE guard_app NOLOGIN;
GRANT USAGE ON SCHEMA public TO guard_app;
GRANT SELECT,UPDATE(window_start,hits) ON ag_credentials TO guard_app;
GRANT SELECT,INSERT,DELETE ON ag_nonce TO guard_app;
GRANT SELECT,INSERT,UPDATE ON ag_mandates,ag_shops,ag_tx,ledger_transactions TO guard_app;
GRANT SELECT,INSERT ON ag_audit TO guard_app;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
