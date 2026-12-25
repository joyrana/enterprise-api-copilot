# Onboarding your APIs

The copilot can find, explain and call any API that has an OpenAPI 3 description and is served by
a configured gateway. Descriptions belong to one tenant: other tenants cannot see or call them.

1. **Give the tenant its gateway paths.** All tenants share the gateway credential of an
   environment, so the operator decides which paths each may describe:

   ```bash
   COPILOT_API_PATHS='{"acme": ["/billing/"], "globex": ["/ledger/"]}'   # Helm: apiPaths
   ```

   Outside local mode a tenant without an entry cannot publish.

2. **Publish** as somebody with `apis:manage` (the `admin` role by default):

   ```bash
   copilot specs publish billing billing.yaml --check   # validate only
   copilot specs publish billing billing.yaml
   ```

3. **Use it.** `copilot ask "Get the invoice with invoice_id: INV-9"`. Without a model, name the
   values as the API does: `field = value`, or paste a JSON object. Missing values are asked for.

`copilot specs history`, `restore` and `remove` manage revisions. Every change is in the audit
trail. Other replicas pick a change up within three seconds.

## What is checked

- OpenAPI 3.0 or 3.1, up to 2 MB and 2,000 operations; every operation has a unique `operationId`.
- Paths are plain and below the tenant's prefixes; `servers` is ignored.
- Schemas are valid, and patterns are not of a form known to be very slow.
- Warnings, which do not stop you: required headers the copilot never sends, bodies that are not
  JSON, and creating operations that do not require an `Idempotency-Key`.

## Limits

- One gateway and one set of client credentials per environment, whatever the tenant.
- Request bodies must be JSON.
- The model's prompts were evaluated on the bundled synthetic APIs. For your own APIs a variant of
  the intent prompt is used that has not been measured with a live model: try it on your requests
  before you rely on it.
