"""The production policy engine: a reviewed file decides, and mistakes in it stop start-up."""

from __future__ import annotations

from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import ValidationError

from ai.bootstrap import Settings, build_services
from skills.runtime.contracts import Principal
from skills.runtime.policy import DEFAULT_ROLE_PERMISSIONS, FilePolicyEngine, PolicyFile
from tests.support import public_text

DEFAULT = Path(__file__).resolve().parents[2] / "deployment" / "policy" / "default.yaml"


def who(*roles: str) -> Principal:
    return Principal(subject="x", tenant_id="t", roles=frozenset(roles))


async def allowed(engine: FilePolicyEngine, role: str, permission: str, env: str) -> bool:
    return (await engine.decide(who(role), frozenset({permission}), env)).allowed


async def test_shipped_policy() -> None:
    engine = FilePolicyEngine.load(DEFAULT)
    assert await allowed(engine, "developer", "api:invoke:write", "sandbox")
    assert not await allowed(engine, "developer", "api:invoke:write", "production")
    assert await allowed(engine, "admin", "api:invoke:write", "production")
    assert not await allowed(engine, "viewer", "runs:read:all", "sandbox")
    assert not await allowed(engine, "unknown-role", "catalog:read", "sandbox")


def test_the_development_table_matches_the_shipped_policy() -> None:
    policy = FilePolicyEngine.load(DEFAULT)._policy
    assert dict(policy.roles) == dict(DEFAULT_ROLE_PERMISSIONS)


@pytest.mark.parametrize(
    "broken",
    [
        {"version": 1, "roles": {"a": ["api:invoke:wirte"]}},
        {"version": 1, "roles": {}, "enviroments": {}},
        {"version": 2, "roles": {}},
        {"version": 1, "roles": {}, "environments": {"prod": {"ghost": []}}},
    ],
)
def test_mistakes_are_errors(broken: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        PolicyFile.model_validate(broken)


def test_production_mode_starts_with_a_policy_file_and_only_then(tmp_path: Path) -> None:
    env = {
        "COPILOT_RUNTIME_MODE": "production",
        "COPILOT_PLATFORM_PUBLIC_KEY": public_text(ec.generate_private_key(ec.SECP256R1())),
        "COPILOT_LLM_PROVIDER": "none",
        "COPILOT_STATE_DB": str(tmp_path / "s.db"),
    }
    with pytest.raises(RuntimeError, match="COPILOT_POLICY_FILE"):
        build_services(Settings.from_env(env))
    services = build_services(Settings.from_env({**env, "COPILOT_POLICY_FILE": str(DEFAULT)}))
    assert isinstance(services.policy, FilePolicyEngine)
    shared = {**env, "COPILOT_POLICY_FILE": str(DEFAULT), "COPILOT_PLATFORM_PUBLIC_KEY": ""}
    with pytest.raises(RuntimeError, match="COPILOT_PLATFORM_PUBLIC_KEY"):
        build_services(Settings.from_env({**shared, "COPILOT_APPROVAL_KEY": "k" * 40}))
