"""Production sign-in against a real identity provider (Keycloak) and the real Spring backend.

Opt-in: ``COPILOT_TEST_OIDC_ISSUER=http://localhost:8180/realms/copilot`` with the realm from
``deployment/keycloak/copilot-realm.json`` (its passwords equal the user names, development only).
"""

from __future__ import annotations

import base64
import hashlib
import html
import os
import re
import secrets
from collections.abc import Iterator
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from tests.contract import spring_target
from tests.support import Harness

ISSUER = os.environ.get("COPILOT_TEST_OIDC_ISSUER", "")
REDIRECT = "http://localhost:3000/auth/callback"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not ISSUER, reason="COPILOT_TEST_OIDC_ISSUER not set"),
    pytest.mark.skipif(spring_target.spring_jar() is None, reason="Spring jar not built"),
]


@pytest.fixture(scope="module")
def env() -> Iterator[tuple[httpx.Client, Harness]]:
    production_like = {
        "SPRING_PROFILES_ACTIVE": "",
        "APP_ENV": "",
        "COPILOT_DEV_TOKEN_ENABLED": "false",
        "COPILOT_PLATFORM_TOKEN_KEY": "",
        "COPILOT_OIDC_ISSUER_URI": ISSUER,
        "COPILOT_OIDC_ROLES_CLAIM": "realm_access.roles",
        "COPILOT_OIDC_WEB_CLIENT_ID": "copilot-web",
        "COPILOT_OIDC_CLI_CLIENT_ID": "copilot-cli",
        "COPILOT_ENVIRONMENTS": "sandbox,staging",
    }
    with spring_target.spring_stack(production_like) as stack:
        yield stack


def _login_page(browser: httpx.Client, page: httpx.Response, user: str) -> httpx.Response:
    action = re.search(r'action="([^"]+)"', page.text)
    assert action, page.text[:500]
    return browser.post(html.unescape(action.group(1)), data={"username": user, "password": user})


def sign_in(user: str) -> str:
    """The web app's flow: authorization code with PKCE, through Keycloak's own login page."""
    meta = httpx.get(f"{ISSUER}/.well-known/openid-configuration").json()
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    with httpx.Client() as browser:
        page = browser.get(
            meta["authorization_endpoint"],
            params={
                "client_id": "copilot-web",
                "response_type": "code",
                "scope": "openid profile",
                "redirect_uri": REDIRECT,
                "state": "s",
                "code_challenge": challenge.rstrip(b"=").decode(),
                "code_challenge_method": "S256",
            },
        )
        back = _login_page(browser, page, user)
    assert back.status_code == 302, back.text[:500]
    code = parse_qs(urlsplit(back.headers["location"]).query)["code"][0]
    tokens = httpx.post(
        meta["token_endpoint"],
        data={
            "grant_type": "authorization_code",
            "client_id": "copilot-web",
            "code": code,
            "redirect_uri": REDIRECT,
            "code_verifier": verifier,
        },
    )
    assert tokens.status_code == 200, tokens.text
    return str(tokens.json()["access_token"])


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_clients_learn_how_to_sign_in(env: tuple[httpx.Client, Harness]) -> None:
    config = env[0].get("/api/v1/auth/config").json()
    assert config["mode"] == "oidc" and config["issuer"] == ISSUER
    assert config["web_client_id"] == "copilot-web" and config["cli_client_id"] == "copilot-cli"
    assert config["environments"] == ["sandbox", "staging"]


def test_development_sign_in_does_not_exist(env: tuple[httpx.Client, Harness]) -> None:
    refused = env[0].post("/api/v1/auth/dev-token", json={"subject": "root"})
    assert refused.status_code == 404


def test_an_approved_write_with_real_identities(env: tuple[httpx.Client, Harness]) -> None:
    client, h = env
    alice, priya, vic = sign_in("alice"), sign_in("priya"), sign_in("vic")
    me = client.get("/api/v1/me", headers=auth(alice)).json()
    assert me["tenant_id"] == "acme" and "developer" in me["roles"]
    before = len(h.app.state.sandbox.tenant("acme").payments)
    run = client.post(
        "/api/v1/runs",
        headers=auth(alice),
        json={"query": "Create a payment of ₹750 for customer cust_acm0002"},
    ).json()
    assert run["status"] == "AWAITING_APPROVAL", run
    path = f"/api/v1/runs/{run['run_id']}"
    body = {"action_hash": run["pending_approval"]["action_hash"]}
    assert client.get(path, headers=auth(vic)).status_code == 404
    assert client.post(f"{path}/approve", headers=auth(alice), json=body).status_code == 403
    done = client.post(f"{path}/approve", headers=auth(priya), json=body)
    assert done.json()["status"] == "COMPLETED", done.text
    assert len(h.app.state.sandbox.tenant("acme").payments) == before + 1


def test_tampered_tokens_are_refused(env: tuple[httpx.Client, Harness]) -> None:
    head, payload, signature = sign_in("vic").split(".")
    padded = payload + "=" * (-len(payload) % 4)
    forged = base64.urlsafe_b64decode(padded).replace(b'"viewer"', b'"admin"')
    token = f"{head}.{base64.urlsafe_b64encode(forged).rstrip(b'=').decode()}.{signature}"
    assert env[0].get("/api/v1/me", headers=auth(token)).status_code == 401


def test_the_cli_device_flow(env: tuple[httpx.Client, Harness]) -> None:
    meta = httpx.get(f"{ISSUER}/.well-known/openid-configuration").json()
    device = httpx.post(
        meta["device_authorization_endpoint"],
        data={"client_id": "copilot-cli", "scope": "openid"},
    ).json()
    with httpx.Client(follow_redirects=True) as browser:
        page = browser.get(device["verification_uri_complete"])
        consent = _login_page(browser, page, "alice")
        action = re.search(r'action="([^"]+)"', consent.text)
        assert action, consent.text[:500]
        code = re.search(r'name="code" value="([^"]+)"', consent.text)
        target = str(consent.url.join(html.unescape(action.group(1))))
        browser.post(target, data={"code": code.group(1) if code else "", "accept": "Yes"})
    tokens = httpx.post(
        meta["token_endpoint"],
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": device["device_code"],
            "client_id": "copilot-cli",
        },
    )
    assert tokens.status_code == 200, tokens.text
    me = env[0].get("/api/v1/me", headers=auth(tokens.json()["access_token"]))
    assert me.status_code == 200 and "developer" in me.json()["roles"]
