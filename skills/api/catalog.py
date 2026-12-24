"""API catalog: OpenAPI operations with tenant visibility and hybrid search.

Shared descriptions (configuration) are visible to everyone. A tenant's own descriptions are
visible to that tenant only, in an index of their own: other tenants' texts neither appear in
results nor influence their ranking.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from pydantic import BaseModel

from ai.knowledge.documents import PUBLIC_TENANT, SourceType
from ai.knowledge.ingest import Ingestor
from ai.knowledge.openapi import ApiOperation, ApiSpec, operation_documents
from ai.knowledge.retrieval import Embedder, KnowledgeIndex, RetrievalMode

_WORD = re.compile(r"[A-Z]?[a-z]{2,}")


class CatalogHit(BaseModel):
    operation: ApiOperation
    source_id: str
    score: float
    rank: int


@dataclass(frozen=True)
class Vocabulary:
    """How people name what the caller's own APIs do, for recognising requests."""

    titles: tuple[str, ...] = ()
    verbs: frozenset[str] = frozenset()
    nouns: frozenset[str] = frozenset()

    @classmethod
    def of(cls, specs: Sequence[ApiSpec]) -> Vocabulary:
        verbs: set[str] = set()
        nouns: set[str] = set()
        for op in (op for spec in specs for op in spec.operations):
            words = [w.lower() for w in _WORD.findall(op.operation_id)]
            verbs.update(words[:1])
            for segment in op.path.split("/"):
                if "{" not in segment:
                    nouns.update(w.lower() for w in _WORD.findall(segment) if len(w) > 2)
        nouns |= {n[:-1] for n in nouns if n.endswith("s") and len(n) > 3}
        return cls(tuple(s.title for s in specs), frozenset(verbs), frozenset(nouns - verbs))


@dataclass(frozen=True)
class _TenantView:
    specs: dict[str, ApiSpec] = field(default_factory=dict)
    operations: dict[str, ApiOperation] = field(default_factory=dict)
    index: KnowledgeIndex | None = None
    vocabulary: Vocabulary = field(default_factory=Vocabulary)


class ApiCatalog:
    def __init__(self, embedder: Embedder | None = None) -> None:
        self._embedder = embedder
        self.index = KnowledgeIndex(embedder)
        self._ingestor = Ingestor(self.index)
        self._shared: dict[str, ApiOperation] = {}
        self._shared_specs: dict[str, ApiSpec] = {}
        self._demo: set[str] = set()
        self._tenants: dict[str, _TenantView] = {}

    def register(self, spec: ApiSpec, *, demo: bool = False) -> None:
        """Add a description every tenant sees. ``demo`` marks the bundled synthetic APIs."""
        for op in spec.operations:
            existing = self._shared.get(op.operation_id)
            if existing and existing.api_id != spec.api_id:
                raise ValueError(
                    f"operationId '{op.operation_id}' already registered by {existing.api_id}"
                )
            self._shared[op.operation_id] = op
        self._shared_specs[spec.api_id] = spec
        if demo:
            self._demo.add(spec.api_id)
        self._ingestor.ingest(operation_documents(spec, tenant_id=PUBLIC_TENANT))

    def set_tenant(self, tenant_id: str, specs: Sequence[ApiSpec]) -> None:
        """Replace all of a tenant's own descriptions at once (readers see old or new)."""
        if not specs:
            self._tenants.pop(tenant_id, None)
            return
        embedder = self._embedder
        if embedder is not None and hasattr(embedder, "fit"):
            embedder = copy.deepcopy(embedder)  # it learns from its corpus
        index = KnowledgeIndex(embedder)
        documents = [d for s in specs for d in operation_documents(s, tenant_id=tenant_id)]
        shared = [
            d
            for s in self._shared_specs.values()
            for d in operation_documents(s, tenant_id=PUBLIC_TENANT)
        ]
        Ingestor(index).ingest([*shared, *documents])
        own = [s for s in self._shared_specs.values() if s.api_id not in self._demo]
        self._tenants[tenant_id] = _TenantView(
            specs={s.api_id: s for s in specs},
            operations={op.operation_id: op for s in specs for op in s.operations},
            index=index,
            vocabulary=Vocabulary.of([*own, *specs]),
        )

    def _view(self, tenant_id: str) -> _TenantView:
        return self._tenants.get(tenant_id) or _TenantView()

    def get(self, operation_id: str, *, tenant_id: str) -> ApiOperation | None:
        return self._view(tenant_id).operations.get(operation_id) or self._shared.get(operation_id)

    def operations(self, *, tenant_id: str) -> list[ApiOperation]:
        return list({**self._shared, **self._view(tenant_id).operations}.values())

    def shared_specs(self) -> list[ApiSpec]:
        return list(self._shared_specs.values())

    def tenant_specs(self, tenant_id: str) -> list[ApiSpec]:
        return list(self._view(tenant_id).specs.values())

    def vocabulary(self, tenant_id: str) -> Vocabulary:
        """Of everything the tenant sees except the bundled demo APIs, whose words are built in."""
        if tenant_id in self._tenants:
            return self._tenants[tenant_id].vocabulary
        return Vocabulary.of([s for s in self._shared_specs.values() if s.api_id not in self._demo])

    def search(
        self, query: str, *, tenant_id: str, k: int = 5, mode: RetrievalMode = "hybrid"
    ) -> list[CatalogHit]:
        hits = (self._view(tenant_id).index or self.index).search(
            query, tenant_id=tenant_id, k=k, mode=mode, source_types={SourceType.OPENAPI_OPERATION}
        )
        out: list[CatalogHit] = []
        for hit in hits:
            op = self.get(str(hit.chunk.metadata.get("operation_id")), tenant_id=tenant_id)
            if op is not None:
                out.append(
                    CatalogHit(
                        operation=op, source_id=hit.chunk.chunk_id, score=hit.score, rank=hit.rank
                    )
                )
        return out
