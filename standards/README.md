# Upstream attribution

The AP2 SDK under `ap2/sdk` and the JSON schemas under `standards/ap2` and `standards/ucp` come from the [Google Agentic Commerce AP2 repository](https://github.com/google-agentic-commerce/AP2/tree/e1ea56db72a6385bce3e5c1112b3a56ce60acb43/code/sdk). They retain the upstream Apache 2.0 license in this directory. AgentGuard changed the diagnostic logging in `ap2/sdk/mandate.py` to omit wallet data and avoid writing logs to the parent directory. See `agentguard/protocols.py` for the integration.
