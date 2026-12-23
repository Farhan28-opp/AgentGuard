# Phase audit and validation

The starting point was the only remote branch, main, at `1a7236afefedae60dd6533d69cfc94750f1a0c34`. It contained a hackathon submission, unsigned demo routes, signed reservation operations, a trained model, the Drunix integration and Alembic revisions through 0006. Its original suite produced 221 passes and nine live-test skips. It lacked the described v1 credentials, signed mandate terms migration and independent shopper. The handoff's historical test totals apply to a different source snapshot. This branch reconstructs the missing behavior on the GitHub source. No SerpApi integration is involved.

| Phase | Implementation in this branch | Verification or boundary |
| --- | --- | --- |
| 1 | Protected v1 ASGI service, hashed credentials, expiry, tenant scoping, strict schemas, signed agent writes, policy before risk | Cross-tenant and privilege tests. Original demo runs separately. |
| 2 | Migrations 0007 and 0008, user issuance, restrictive PATCH, revocation, issuer-signed terms, one Drunix root per mandate | Budget and revocation tests. User authentication delegates signing to the issuer. |
| 3 | Independent Ed25519 shopper in reference_agent, HTTP catalog comparison and signed holds | Two merchants and idempotent reserve and release tests. |
| 4 | Signed quotes, product class, optional exact SKU, revisions, discounts, offer validity, final tax and shipping | One SKU per checkout. Repricing at merchant and authorization service. |
| 5 | Merchant-only settlement, immutable checkout hash, live grant and ledger check | Altered, expired, replayed and misdirected grants denied. |
| 6 | PayPal Orders v2 sandbox adapter, seller checks, buyer approval, idempotency, held unknown state and read-only reconciliation | Mock HTTP tests. A real sandbox buyer and seller session remains outstanding. |
| 7 | Attack corpus and concurrency tests covering policy, injected fields, replay, permission and payment channels | 19 labeled prohibited cases plus regression and live ledger tests. |
| 8 | ES256 transaction grant, merchant verifier, signed payment evidence and HMAC audit | Merchant pins issuer public key. Offline signatures cannot prove current revocation status. |
| 9 | UCP checkout subset, AP2 paired open and closed mandate chains and receipt library | Tests using the upstream SDK for matching, mismatched and replay-context inputs. External certification and full protocol discovery remain open. |
| 10 | Merchant registration and Python SDK, FastAPI Grove and independent Starlette Bay | Both are local integrations developed for this study. |
| 11 | KMS signer, API throttling, audit checkpoints, recovery worker, PostgreSQL roles, backup, systemd and Railway entry point | Tested a local dump and restore. KMS is mocked. No managed key rotation, notification delivery, sustained load qualification or external security review. |
| 12 | Two local HTTP stores, reference agent, actual local Drunix ledger, simulated payment and paper | No external retailer deployment, public endpoint, funds movement or field trial. |

## Evidence

* Tested on Python 3.12 with PostgreSQL and local Drunix revision `8090e0ce58802c8a0f13d23a6abe5a2d35456cc5`. The native test network uses PostgreSQL for SQL state and Redis for transient storage. The validation run had 262 passes, zero skips and 20 deprecation warnings. The Go chaincode tests passed. The full Python run includes 32 new tests in `tests/test_guard_v1.py`.
* `experiments/results.json` contains each baseline and guarded decision, timings, five eight-way races and a revocation observation. The permissive endpoint exists only inside the experiment. The policy benchmark substitutes a no-op for risk scoring and uses local authority to isolate deterministic checks. No provider capture runs in that benchmark.
* `experiments/drunix.json` records the two store executions, journal timing, commit IDs and a separate live race. The receipts and ledger states were checked against the local issuer public key and the bridge. Test network IDs are meaningful only on that network. No private keys, raw bearer tokens or customer records are published.
* The 19 cases are intentionally constructed. More tests cover denial of service dependencies, stale carts, expired authorization, duplicate submissions, signature tampering and malicious extra fields. These observations do not imply a general fraud detection rate.
* Read the [paper](AgentGuard-study.pdf) and [operations guide](OPERATIONS.md) before deploying. A separate presentation summarizes the same study.
