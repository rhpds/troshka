"""OpenShift OAuth identity renders one deterministic secret into both objects."""

from pathlib import Path
import subprocess

import yaml


ROOT = Path(__file__).resolve().parents[2]


def _render(*overrides):
    command = [
        "helm", "template", "oauth-test", str(ROOT / "deploy/helm"),
        "--set", "auth.oauthEnabled=true",
        "--set", "route.enabled=true",
        "--set", "auth.oauthClientSecret=pinned-client-secret",
        "--set", "auth.oauthCookieSecret=pinned-cookie-secret",
    ]
    for override in overrides:
        command.extend(["--set", override])
    result = subprocess.run(command, check=True, capture_output=True, text=True)
    return {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(result.stdout) if d}


def test_oauth_client_and_proxy_secret_share_one_pinned_value():
    rendered = _render()
    secret = rendered[("Secret", "troshka-oauth-proxy")]["stringData"]
    assert secret["client-secret"] == "pinned-client-secret"  # pragma: allowlist secret
    assert secret["cookie-secret"] == "pinned-cookie-secret"  # pragma: allowlist secret
    assert rendered[("OAuthClient", "troshka")]["secret"] == "pinned-client-secret"  # pragma: allowlist secret


def test_oauth_identity_is_stable_across_renders():
    first = _render()[("Secret", "troshka-oauth-proxy")]["stringData"]["client-secret"]
    second = _render()[("Secret", "troshka-oauth-proxy")]["stringData"]["client-secret"]
    assert first == second


def test_oauth_client_uses_replace_sync_option():
    client = _render()[("OAuthClient", "troshka")]
    options = client["metadata"]["annotations"]["argocd.argoproj.io/sync-options"]
    assert "Replace=true" in options
