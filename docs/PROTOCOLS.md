# Merchant and wallet integration

## Roles and keys

Use a different credential for each role and tenant. Provision a random 256-bit bearer token with the offline function `agentguard.auth.provision(Actor(tenant,role,subject),expires,key)`. Supply a PEM Ed25519 public key for an agent. A repeat provisioning call replaces that identity's token. Only hashes of the tokens enter PostgreSQL. Use a privileged provisioning login outside the running service. Send the returned secret to its holder through a secret manager. Use TLS for every non-loopback connection.

An operator registers a merchant using `POST /v1/merchants` with an admin bearer. The body is a strict `Shop` object. Supply the verified merchant ID, name, trusted provider payee ID, P-256 public key in PEM and a nonempty list of unique SKU offers. Obtain the key and PayPal seller ID out of band. Updating an offer replaces the whole registration. The merchant and AgentGuard must agree on the new revision before sales resume. Rotate keys after draining holds. Old tokens require archived public keys for verification.

## User delegation

Send a user bearer with `POST /v1/mandates`. This example allows one soft drink and a total authority of ₹100. Set the expiry to a Unix timestamp within the next year.

```python
terms = dict(agent="buyer", merchant="grove", product="soda", currency="INR",
             limit=10000, budget=10000, max_quantity=1, expires=int(time.time())+1800)
```

The default product constraint covers all registered SKUs within that product class. Include `sku="lime"` for exact SKU intent. Both amounts are integer minor units. The cumulative budget belongs to this mandate. Creating another mandate intentionally grants additional authority. AgentGuard signs the terms and identity as an issuer delegation after authenticating the owner. It does not provide user-held nonrepudiation. PATCH the same resource with complete, tighter terms to invalidate open holds, or send `{"revoke":true}`. A change of holder, merchant, currency, class or budget requires a new grant. Revoke the old grant first.

## Agent and merchant sequence

1. The independent `reference_agent.Shopper` reads `GET /v1/me` and `GET /v1/capabilities`. It compares matching quotes from the selected merchant. Its only secret material is its own bearer and Ed25519 key.
2. The store serves `GET /catalog` and `POST /quote`. An order includes agent, SKU, quantity and optional coupon. The store signs the canonical checkout representation as an ES256 JWT. A quote lasts at most ten minutes in these examples.
3. POST `{mandate,quote,checkout}` to `/v1/authorize`. Signed agent POST headers are X-Time (epoch seconds), X-Nonce (20–64 URL-safe alphanumeric, dash or underscore) and X-Signature (standard base64). Sign UTF-8 lines joined with LF in this order, without trailing LF.

   ```text
   sha256hex(bearer)
   POST
   /v1/authorize
   X-Time
   X-Nonce
   sha256hex(raw_request_bytes)
   ```

   Use a new nonce for every retry. A byte-identical quote under the same mandate returns the existing open reservation. POST `{}` with the same signing scheme to `/v1/reservations/{id}/release` to unwind before capture. Committed authority cannot be released by this call.
4. POST `{quote,grant}` to the merchant's `/checkout`. Authenticate the store's own quote, reprice from current inventory and verify the AgentGuard signature with a pinned public key. Keep the cart immutable during acceptance. In a real store, lock the order and use the grant ID as a unique fulfillment key. Never ship on an HTTP success alone.

   ```python
   from merchant_sdk import Merchant
   verifier = Merchant(merchant_id, guard_public_pem, httpx.Client(base_url=guard_url,timeout=100), merchant_token)
   result = verifier.settle(grant, current_checkout)
   if result["state"] == "paid":
       fulfill_once(result["id"])
   ```

   The standalone SDK needs httpx, PyJWT, cryptography and rfc8785. Copy the `merchant_sdk` package into the merchant application. It has no app imports. Grove demonstrates FastAPI middleware. Bay uses Starlette and computes its own minor-unit totals from a stock map.
5. Only the merchant bearer may POST `{grant,checkout}` to `/v1/settle`. The server checks current authority and the bound merchant before dispatch. For PayPal Sandbox, follow the returned approval URL as the sandbox buyer and submit the same quote and grant again before expiry. The merchant should poll `GET /v1/transactions/{id}` for ambiguous responses. Keep status private. A paid retry reuses the signed receipt. The merchant SDK checks its signature, grant digest, transaction ID and capture ID.

## Protocol support and limits

The supported single-line checkout follows the AP2 SDK's UCP checkout profile dated 2026-04-08. The merchant JWT also contains tenant, agent, product class, offer revision, coupon, audience, issuer and time bounds. It has no arbitrary taxes or fees from the agent. The tax, discount and shipping fields are fixed minor-unit amounts per order. The discount is negative on the UCP totals line. Unsupported extra fields, line substitutions, extra items, rounded quantities and missing totals fail closed.

`agentguard.protocols` uses upstream AP2 SD-JWT and KB-SD-JWT code. A wallet calls `present` with its own issuer and delegate P-256 JWKs. Pass the mandate terms, quote, checkout, a verifier-issued fresh nonce and the permitted payment instrument descriptor. A verifier calls `verify_pair` with a pinned public issuer JWK and expected nonce, shop, tenant and instrument. It checks both signatures, holder linkage, audience, time, constraints, merchant signature and checkout JWT hash. It returns the quote and checkout for the normal authorization API. Consume challenges once at the wallet integration boundary. Call `receipt` with actual merchant or provider confirmation fields and `verify_receipt` with the corresponding trusted public JWK. See `test_protocol` for the executable sequence. Native settlement receipts are separate from AP2 receipts. PayPal Sandbox does not issue AP2 evidence in this pilot.

This is a library profile. There is no UCP discovery service, arbitrary multi-item support, third-party wallet federation, payment network credential issuance or conformance certification. An AP2 proof alone cannot mint authority. The upstream Python SDK and schemas are vendored from [AP2 commit e1ea56d](https://github.com/google-agentic-commerce/AP2/tree/e1ea56db72a6385bce3e5c1112b3a56ce60acb43/code/sdk) under [Apache 2.0](../standards/LICENSE). SDK code lives in `ap2/sdk` and schemas in `standards`. Treat any SDK logs as sensitive.
