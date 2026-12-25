"""Composition root: settings → gateway → catalog/knowledge → skills → runtime.

Configuration is read from environment variables (see ``.env.example``):

``COPILOT_RUNTIME_MODE``     ``local`` | ``test`` | ``production`` (default ``local``)
``COPILOT_APPROVAL_KEY``     ≥32-byte secret; required unless mode is local/test, where a
                             random per-process key is generated (approvals then do not
                             survive restarts)
``COPILOT_ENVIRONMENTS``     comma list of enabled environments (default ``sandbox``)
``COPILOT_WRITE_ENVIRONMENTS`` comma list accepting writes (default ``sandbox``)
``COPILOT_GATEWAY_<ENV>_BASE_URL`` / ``_TOKEN_URL`` / ``_CLIENT_ID`` / ``_CLIENT_SECRET``
``COPILOT_POLICY_FILE``      role → permission table (``deployment/policy/default.yaml``);
                             required unless mode is local/test
``COPILOT_ALLOW_SELF_APPROVAL`` ``true`` lets a requester approve their own write (not a
                             delete); default false
``COPILOT_API_PATHS``        JSON object: tenant (or ``*``) -> gateway path prefixes that it may
                             publish APIs for, e.g. ``{"acme": ["/billing/"]}``. Without an
                             entry a tenant cannot publish; in local/test mode every path is open
``COPILOT_SPECS_DIR``        OpenAPI files (``*.yaml``) that every tenant sees. Default: the
                             bundled synthetic APIs in local/test mode, otherwise none
``COPILOT_DOCS_DIR``         Markdown for ``docs.search``: ``public/`` for everybody and
                             ``tenants/<tenant>/``. Same default
``COPILOT_STATE_DB``         durable runs, single-use approvals and idempotency: a
                             ``postgresql://`` URL, or a SQLite path for a single process
                             (in-memory when unset)
``COPILOT_GATEWAY_<ENV>_INSECURE_LOCAL`` ``true`` to allow plain-HTTP/private address for a
                             local sandbox host only
``COPILOT_LLM_PROVIDER``     ``mlx`` (default) | ``anthropic`` | ``none`` (deterministic only)
``COPILOT_LLM_MODEL``        model (default ``mlx-community/Qwen3-4B-Instruct-2507-4bit`` for mlx)
``COPILOT_LLM_BASE_URL``     provider URL (default ``http://127.0.0.1:8000``, ``mlx_lm.server``)
``COPILOT_LLM_TIMEOUT_S``    per-call timeout in seconds (default 120)
``COPILOT_LLM_CONCURRENCY``  model calls in flight at once (default 1, right for mlx-lm)
``COPILOT_LLM_QUEUE_MAX``    runs allowed to wait for the model before new runs get 429 (default 8)

``Settings()`` built in code (tests, evaluations) defaults to ``llm_provider="none"`` so
they stay deterministic; ``Settings.from_env()`` defaults to the local mlx-lm server.
"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, SecretStr

from ai.agent.resolver import IntentResolver
from ai.knowledge.documents import PUBLIC_TENANT
from ai.knowledge.ingest import Ingestor, read_markdown_tree
from ai.knowledge.openapi import load_spec
from ai.knowledge.retrieval import Embedder, HashingEmbedder, KnowledgeIndex, LSAEmbedder
from ai.knowledge.text import tokenize, tokenize_stemmed
from ai.models.base import ModelProvider
from ai.models.factory import build_provider
from ai.models.limiter import FairLimiter, LimitedProvider
from ai.storage.sql_store import SqlAuditSink, SqlRuntimeStore
from ai.telemetry import SpanRecorder, Telemetry
from skills.api.catalog import ApiCatalog
from skills.api.gateway import ApiGateway, GatewayEnvironment
from skills.api.skills import build_api_skills
from skills.docs.search import build_docs_skill
from skills.jwt.inspect import build_jwt_skill
from skills.runtime.approvals import ApprovalSigner, InMemoryApprovalStore
from skills.runtime.audit import AuditSink, InMemoryAuditSink, LoggingAuditSink
from skills.runtime.http_safety import OutboundPolicy, Resolver, SafeHttpClient, system_resolver
from skills.runtime.idempotency import InMemoryIdempotencyStore
from skills.runtime.policy import (
    EnvironmentPolicy,
    FilePolicyEngine,
    LocalPolicyEngine,
    PolicyDecisionPort,
)
from skills.runtime.registry import SkillRegistry
from skills.runtime.runtime import SkillRuntime

REPO_ROOT = Path(__file__).resolve().parent.parent
SANDBOX_DIR = REPO_ROOT / "sandbox"


class Settings(BaseModel):
    runtime_mode: str = "local"
    approval_key: SecretStr | None = None
    environments: frozenset[str] = frozenset({"sandbox"})
    write_environments: frozenset[str] = frozenset({"sandbox"})
    gateways: dict[str, GatewayEnvironment] = Field(default_factory=dict)
    insecure_local_gateways: frozenset[str] = frozenset()
    spec_paths: list[Path] = Field(
        default_factory=lambda: sorted((SANDBOX_DIR / "specs").glob("*.yaml"))
    )
    # Documentation index configuration. "lsa"+"stem" was selected by the v2 retrieval
    # ablation (held-out test ΔMRR +0.24, see docs/evaluation/README.md). The API catalog
    # keeps the hashing/plain baseline: its ablation was inconclusive.
    docs_embedder: str = "lsa"  # lsa | hashing
    docs_analyzer: str = "stem"  # stem | plain
    # Tenant ("*": any other) -> gateway path prefixes it may publish API descriptions for.
    api_paths: dict[str, list[str]] = Field(default_factory=lambda: {"*": ["/"]})
    public_docs_dir: Path | None = SANDBOX_DIR / "docs" / "public"
    tenant_docs_dir: Path | None = SANDBOX_DIR / "docs" / "tenants"
    # Durable runs/approvals/idempotency: a SQLite path or postgresql:// URL; None = in-memory.
    policy_file: Path | None = None  # required outside local/test
    # Let the requester approve their own write. Deletes always need a second person.
    allow_self_approval: bool = False
    state_db: str | None = Field(default=None, repr=False)
    max_response_bytes: int = 1_000_000
    http_timeout_s: float = 10.0
    llm_provider: str = "none"  # mlx | anthropic | none
    llm_model: str | None = None
    llm_base_url: str | None = None
    llm_timeout_s: float = 120.0
    # mlx_lm.server handles one request at a time; more concurrent calls only queue inside it.
    llm_concurrency: int = 1
    llm_queue_max: int = 8

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = dict(os.environ if env is None else env)

        def split(name: str, default: str) -> frozenset[str]:
            return frozenset(x.strip() for x in env.get(name, default).split(",") if x.strip())

        environments = split("COPILOT_ENVIRONMENTS", "sandbox")
        gateways: dict[str, GatewayEnvironment] = {}
        insecure: set[str] = set()
        for name in environments:
            prefix = f"COPILOT_GATEWAY_{name.upper()}_"
            if f"{prefix}BASE_URL" not in env:
                continue
            gateways[name] = GatewayEnvironment(
                name=name,
                base_url=env[f"{prefix}BASE_URL"],
                token_url=env[f"{prefix}TOKEN_URL"],
                client_id=env[f"{prefix}CLIENT_ID"],
                client_secret=SecretStr(env[f"{prefix}CLIENT_SECRET"]),
                kind=env.get(f"{prefix}KIND", "apigee-runtime"),
            )
            if env.get(f"{prefix}INSECURE_LOCAL", "").lower() == "true":
                insecure.add(name)
        key = env.get("COPILOT_APPROVAL_KEY")
        mode = env.get("COPILOT_RUNTIME_MODE", "local")
        bundled = mode in {"local", "test"}
        specs_dir = env.get("COPILOT_SPECS_DIR") or (str(SANDBOX_DIR / "specs") if bundled else "")
        docs_dir = env.get("COPILOT_DOCS_DIR") or (str(SANDBOX_DIR / "docs") if bundled else "")
        for directory in filter(None, (specs_dir, docs_dir)):
            if not Path(directory).is_dir():
                raise ValueError(f"{directory} is not a directory")
        return cls(
            runtime_mode=mode,
            spec_paths=sorted(Path(specs_dir).glob("*.yaml")) if specs_dir else [],
            public_docs_dir=Path(docs_dir) / "public" if docs_dir else None,
            tenant_docs_dir=Path(docs_dir) / "tenants" if docs_dir else None,
            api_paths=_api_paths(env.get("COPILOT_API_PATHS", ""), {"*": ["/"]} if bundled else {}),
            approval_key=SecretStr(key) if key else None,
            environments=environments,
            write_environments=split("COPILOT_WRITE_ENVIRONMENTS", "sandbox"),
            gateways=gateways,
            insecure_local_gateways=frozenset(insecure),
            policy_file=Path(env["COPILOT_POLICY_FILE"])
            if env.get("COPILOT_POLICY_FILE")
            else None,
            allow_self_approval=env.get("COPILOT_ALLOW_SELF_APPROVAL", "").lower() == "true",
            state_db=env.get("COPILOT_STATE_DB") or None,
            llm_provider=env.get("COPILOT_LLM_PROVIDER", "").strip().lower() or "mlx",
            llm_model=env.get("COPILOT_LLM_MODEL") or None,
            llm_base_url=env.get("COPILOT_LLM_BASE_URL") or None,
            llm_timeout_s=float(env.get("COPILOT_LLM_TIMEOUT_S") or 120),
            llm_concurrency=int(env.get("COPILOT_LLM_CONCURRENCY") or 1),
            llm_queue_max=int(env.get("COPILOT_LLM_QUEUE_MAX") or 8),
        )


def _api_paths(raw: str, default: dict[str, list[str]]) -> dict[str, list[str]]:
    if not raw.strip():
        return default
    try:
        value = json.loads(raw)
        ok = isinstance(value, dict) and all(
            isinstance(paths, list)
            and all(isinstance(p, str) and p[:1] == "/" and p[-1:] == "/" for p in paths)
            for paths in value.values()
        )
    except ValueError:
        ok = False
    if not ok:
        raise ValueError(
            'COPILOT_API_PATHS must be JSON such as {"acme": ["/billing/"]}; '
            "every prefix starts and ends with '/'"
        )
    return {str(k): list(v) for k, v in value.items()}


@dataclass
class Services:
    settings: Settings
    registry: SkillRegistry
    runtime: SkillRuntime
    catalog: ApiCatalog
    knowledge: KnowledgeIndex
    ingestor: Ingestor
    gateway: ApiGateway
    approval_signer: ApprovalSigner
    audit: AuditSink
    telemetry: Telemetry
    policy: PolicyDecisionPort
    state: SqlRuntimeStore | None = None
    llm: ModelProvider | None = None


def _outbound_policy(settings: Settings) -> OutboundPolicy:
    hosts: set[str] = set()
    ports: set[int] = {443}
    insecure: set[str] = set()
    for name, gw in settings.gateways.items():
        for url in (gw.base_url, gw.token_url):
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
            hosts.add(host)
            ports.add(parts.port or (443 if parts.scheme == "https" else 80))
            if name in settings.insecure_local_gateways:
                insecure.add(host)
    return OutboundPolicy(
        allowed_hosts=frozenset(hosts),
        allowed_ports=frozenset(ports),
        insecure_http_hosts=frozenset(insecure),
        private_network_hosts=frozenset(insecure),
        max_response_bytes=settings.max_response_bytes,
        timeout_s=settings.http_timeout_s,
    )


def _signing_key(settings: Settings) -> bytes:
    if settings.approval_key is not None:
        return settings.approval_key.get_secret_value().encode()
    if settings.runtime_mode in {"local", "test"}:
        return secrets.token_bytes(32)
    raise RuntimeError("COPILOT_APPROVAL_KEY is required outside local/test mode")


def _limited(settings: Settings) -> ModelProvider | None:
    """The configured provider behind the concurrency limiter (injected providers are not)."""
    provider = build_provider(
        settings.llm_provider,
        model=settings.llm_model,
        base_url=settings.llm_base_url,
        timeout_s=settings.llm_timeout_s,
    )
    if provider is None:
        return None
    return LimitedProvider(provider, FairLimiter(settings.llm_concurrency, settings.llm_queue_max))


def build_services(
    settings: Settings,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: Resolver = system_resolver,
    policy: PolicyDecisionPort | None = None,
    embedder: Embedder | None = None,
    audit: AuditSink | None = None,
    recorder: SpanRecorder | None = None,
    llm: ModelProvider | None = None,
) -> Services:
    if policy is None and settings.policy_file is not None:
        policy = FilePolicyEngine.load(settings.policy_file)
    if policy is None and settings.runtime_mode not in {"local", "test"}:
        raise RuntimeError(
            "COPILOT_POLICY_FILE is required outside local/test mode; the built-in role table "
            "is a development stand-in (ADR-0013)"
        )
    telemetry = Telemetry(recorder)
    state = SqlRuntimeStore.open(settings.state_db) if settings.state_db else None
    http = SafeHttpClient(_outbound_policy(settings), transport=transport, resolver=resolver)
    gateway = ApiGateway(settings.gateways, http)

    catalog = ApiCatalog(embedder)
    for path in settings.spec_paths:
        catalog.register(
            load_spec(path.read_text(encoding="utf-8"), api_id=path.stem),
            demo=path.resolve().is_relative_to(SANDBOX_DIR),
        )

    if embedder is not None:
        knowledge = KnowledgeIndex(embedder)
    else:
        analyzer = tokenize_stemmed if settings.docs_analyzer == "stem" else tokenize
        docs_embedder: Embedder = (
            LSAEmbedder(analyzer=analyzer)
            if settings.docs_embedder == "lsa"
            else HashingEmbedder(analyzer=analyzer)
        )
        knowledge = KnowledgeIndex(docs_embedder, analyzer=analyzer)
    ingestor = Ingestor(knowledge)
    if settings.public_docs_dir and settings.public_docs_dir.is_dir():
        docs, _ = read_markdown_tree(settings.public_docs_dir, tenant_id=PUBLIC_TENANT)
        ingestor.ingest(docs)
    if settings.tenant_docs_dir and settings.tenant_docs_dir.is_dir():
        for tenant_dir in sorted(p for p in settings.tenant_docs_dir.iterdir() if p.is_dir()):
            docs, _ = read_markdown_tree(tenant_dir, tenant_id=tenant_dir.name)
            # Prefix doc ids with the tenant so identical file names never collide.
            ingestor.ingest(
                [d.model_copy(update={"doc_id": f"{tenant_dir.name}/{d.doc_id}"}) for d in docs]
            )

    registry = SkillRegistry()
    for skill in build_api_skills(catalog, gateway):
        registry.register(skill)
    registry.register(build_jwt_skill())
    registry.register(build_docs_skill(knowledge))

    IntentResolver(registry).validate()  # every actionable intent must have skills
    signer = ApprovalSigner(_signing_key(settings))
    audit_sink = audit or (
        InMemoryAuditSink()
        if settings.runtime_mode == "test"
        else SqlAuditSink(state)
        if state is not None
        else LoggingAuditSink()
    )
    policy = policy or LocalPolicyEngine()
    runtime = SkillRuntime(
        registry=registry,
        policy=policy,
        environments=EnvironmentPolicy(
            allowed=settings.environments, write_enabled=settings.write_environments
        ),
        approval_signer=signer,
        approval_store=state if state is not None else InMemoryApprovalStore(),
        idempotency_store=state if state is not None else InMemoryIdempotencyStore(),
        audit_sink=audit_sink,
        telemetry=telemetry,
        allow_self_approval=settings.allow_self_approval,
    )
    return Services(
        settings=settings,
        registry=registry,
        runtime=runtime,
        catalog=catalog,
        knowledge=knowledge,
        ingestor=ingestor,
        gateway=gateway,
        approval_signer=signer,
        audit=audit_sink,
        telemetry=telemetry,
        policy=policy,
        state=state,
        llm=llm or _limited(settings),
    )
