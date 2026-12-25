# Deployment

Three images (`agent`, `backend`, `frontend`), one PostgreSQL database, an OpenID Connect provider
and, unless `llm.provider` is `none`, a model server. The browser talks to `frontend` only, which
proxies `/api` to `backend`; only `backend` talks to `agent`.

## Try it with Docker Compose (development)

```bash
./setup.sh          # creates .env with random development secrets
make docker-up      # http://localhost:3000, sign in as alice, approve as priya
```

It runs the agent in production mode on PostgreSQL, with synthetic APIs and development sign-in.
`COMPOSE_LLM_PROVIDER=mlx` uses an mlx-lm server on the host; the default needs no model.

## Kubernetes

1. Create the database and a Secret:

   ```bash
   openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out signing.pem
   openssl pkey -in signing.pem -pubout -out signing.pub.pem
   kubectl create secret generic copilot-keys \
     --from-file=signing-key=signing.pem --from-file=signing-public-key=signing.pub.pem \
     --from-literal=postgres-password='…'
   ```

2. Register two **public** clients at the identity provider: the web app (authorization code with
   PKCE, redirect `https://<host>/auth/callback`) and the CLI (device authorization). Access tokens
   need the audience `copilot-platform`, a tenant claim and a roles claim whose values match the
   policy file (`viewer`, `developer`, `approver`, `admin`). A working example for Keycloak is
   `deployment/keycloak/copilot-realm.json`.

3. Install:

   ```yaml
   # values-prod.yaml
   existingSecret: copilot-keys
   database: { host: db.internal, sslmode: verify-full }
   auth: { issuer: "https://idp.example.com/realms/copilot", rolesClaim: realm_access.roles }
   environments: [staging, production]
   writeEnvironments: [staging]
   apiPaths: { acme: ["/billing/"] } # who may publish which APIs, see onboarding-apis.md
   defaultEnvironment: staging
   agent:
     env:
       COPILOT_GATEWAY_STAGING_BASE_URL: https://api-staging.example.com
       COPILOT_GATEWAY_STAGING_TOKEN_URL: https://api-staging.example.com/oauth/token
       COPILOT_GATEWAY_STAGING_CLIENT_ID: copilot
     envFromSecrets: [copilot-gateways] # COPILOT_GATEWAY_STAGING_CLIENT_SECRET
   ingress: { enabled: true, host: copilot.example.com, tlsSecret: copilot-tls }
   ```

   ```bash
   # From a release (docs/operations/releasing.md), or from a checkout with built images:
   helm install copilot deployment/helm/enterprise-api-copilot -f values-prod.yaml
   ```

The chart refuses to install when something required is missing. Pods run without root, with a
read-only file system and no Kubernetes API access. Network policies allow web to backend to agent
only. A daily job applies `retention.days`.

## What CI proves

`deploy-test.yml` builds the images and carries one approved write from the web server to the
synthetic API, first with Compose, then with this chart in a kind cluster.
