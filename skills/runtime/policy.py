"""Policy decision point (PDP) interface and the local, deterministic implementation.

The skill runtime is the policy *enforcement* point. Decisions come from a
:class:`PolicyDecisionPort`. In production that port is backed by the Spring Boot
platform (ADR-0005). :class:`LocalPolicyEngine` is a dev/test implementation with an
explicit, read-only role → permission table. :class:`FilePolicyEngine` is the production
implementation (ADR-0013): the same decision from a reviewed, mounted policy file.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Protocol

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from skills.runtime.contracts import Principal

# Permission vocabulary. Keep it small and explicit.
CATALOG_READ = "catalog:read"
DOCS_READ = "docs:read"
TOKEN_INSPECT = "token:inspect"  # noqa: S105 - permission name, not a credential
CODE_GENERATE = "code:generate"
API_INVOKE_READ = "api:invoke:read"
API_INVOKE_WRITE = "api:invoke:write"
API_INVOKE_DELETE = "api:invoke:delete"
APPROVAL_GRANT = "approval:grant"
RUNS_READ_ALL = "runs:read:all"  # colleagues' runs in the same tenant; own runs need nothing
AUDIT_READ = "audit:read"
APIS_MANAGE = "apis:manage"  # publish, restore and remove the tenant's API descriptions

ALL_PERMISSIONS = frozenset(
    {
        CATALOG_READ,
        DOCS_READ,
        TOKEN_INSPECT,
        CODE_GENERATE,
        API_INVOKE_READ,
        API_INVOKE_WRITE,
        API_INVOKE_DELETE,
        APPROVAL_GRANT,
        RUNS_READ_ALL,
        AUDIT_READ,
        APIS_MANAGE,
    }
)

_VIEWER = frozenset({CATALOG_READ, DOCS_READ, TOKEN_INSPECT, CODE_GENERATE})

DEFAULT_ROLE_PERMISSIONS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "viewer": _VIEWER,
        "developer": _VIEWER | {API_INVOKE_READ, API_INVOKE_WRITE},
        "approver": frozenset({APPROVAL_GRANT, RUNS_READ_ALL}),
        "admin": ALL_PERMISSIONS,
    }
)


class PolicyDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    allowed: bool
    reason: str
    missing_permissions: frozenset[str] = frozenset()


class PolicyDecisionPort(Protocol):
    async def decide(
        self, principal: Principal, permissions: frozenset[str], environment: str
    ) -> PolicyDecision: ...


class EnvironmentPolicy(BaseModel):
    """Which environments exist and which of them accept writes.

    Anything not listed is rejected before policy is even consulted. Production writes
    are disabled unless an environment is explicitly listed in ``write_enabled``.
    """

    model_config = ConfigDict(frozen=True)

    allowed: frozenset[str] = Field(default=frozenset({"sandbox"}))
    write_enabled: frozenset[str] = Field(default=frozenset({"sandbox"}))

    def is_allowed(self, environment: str) -> bool:
        return environment in self.allowed

    def writes_enabled(self, environment: str) -> bool:
        return environment in self.allowed and environment in self.write_enabled


class LocalPolicyEngine:
    """Deterministic RBAC for local development and tests. Not a production PDP."""

    def __init__(
        self,
        role_permissions: Mapping[str, Iterable[str]] = DEFAULT_ROLE_PERMISSIONS,
    ) -> None:
        self._roles: Mapping[str, frozenset[str]] = MappingProxyType(
            {role: frozenset(perms) for role, perms in role_permissions.items()}
        )

    def permissions_for(self, principal: Principal) -> frozenset[str]:
        granted: set[str] = set()
        for role in principal.roles:
            granted |= self._roles.get(role, frozenset())
        return frozenset(granted)

    async def decide(
        self, principal: Principal, permissions: frozenset[str], environment: str
    ) -> PolicyDecision:
        missing = permissions - self.permissions_for(principal)
        if missing:
            return PolicyDecision(
                allowed=False,
                reason=f"missing permissions: {', '.join(sorted(missing))}",
                missing_permissions=frozenset(missing),
            )
        return PolicyDecision(allowed=True, reason="all required permissions granted")


class PolicyFile(BaseModel):
    """Schema of ``COPILOT_POLICY_FILE``. Unknown keys and permissions are errors, so a typo
    cannot silently grant or remove anything."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1]
    # Permissions of each role in every environment.
    roles: dict[str, frozenset[str]]
    # environment -> role -> permissions, replacing ``roles`` for that role there.
    environments: dict[str, dict[str, frozenset[str]]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _known(self) -> PolicyFile:
        for table in (self.roles, *self.environments.values()):
            for role, permissions in table.items():
                unknown = permissions - ALL_PERMISSIONS
                if unknown:
                    raise ValueError(f"role '{role}' has unknown permissions: {sorted(unknown)}")
        for environment, table in self.environments.items():
            undefined = set(table) - set(self.roles)
            if undefined:
                raise ValueError(f"{environment}: roles not defined in 'roles': {undefined}")
        return self


class FilePolicyEngine:
    """Deny by default; roles come from the verified identity token, permissions from the file."""

    def __init__(self, policy: PolicyFile) -> None:
        self._policy = policy

    @classmethod
    def load(cls, path: Path) -> FilePolicyEngine:
        return cls(PolicyFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8"))))

    async def decide(
        self, principal: Principal, permissions: frozenset[str], environment: str
    ) -> PolicyDecision:
        overrides = self._policy.environments.get(environment, {})
        granted: set[str] = set()
        for role in principal.roles:
            granted |= overrides.get(role, self._policy.roles.get(role, frozenset()))
        missing = permissions - granted
        return PolicyDecision(
            allowed=not missing,
            reason=f"missing permissions: {', '.join(sorted(missing))}"
            if missing
            else "all required permissions granted",
            missing_permissions=frozenset(missing),
        )
