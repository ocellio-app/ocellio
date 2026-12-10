"""Release identity surfaced at /health (deploy verification)."""
from pathlib import Path

from ocellio import version as v
from ocellio.settings import Settings, settings

REPO = Path(__file__).resolve().parents[1]


def test_release_info_shape():
    info = v.release_info()
    assert set(info) == {"version", "commit", "release"}
    assert isinstance(info["version"], str) and info["version"]
    assert isinstance(info["commit"], str) and info["commit"]
    assert info["release"] == f"v{info['version']}" or info["release"]


def test_build_commit_from_settings(monkeypatch):
    monkeypatch.setattr(settings, "git_sha", "deadbeefcafe")
    assert v.build_commit() == "deadbeefcafe"


def test_build_commit_defaults_to_unknown(monkeypatch):
    monkeypatch.setattr(settings, "git_sha", "")
    assert v.build_commit() == "unknown"


def test_release_tag_override_and_fallback(monkeypatch):
    monkeypatch.setattr(settings, "release", "v9.9.9")
    assert v.release_tag() == "v9.9.9"
    monkeypatch.setattr(settings, "release", "")
    assert v.release_tag() == f"v{v.app_version()}"


# D12: the commit must come from Coolify's per-deploy SOURCE_COMMIT, not from a
# value someone stored once. Coolify injects SOURCE_COMMIT into every compose
# service via the auto-added `.env` env_file — but only while no stored
# variable of that name exists.

def test_git_sha_falls_back_to_coolify_source_commit(monkeypatch):
    monkeypatch.delenv("OCELLIO_GIT_SHA", raising=False)
    monkeypatch.setenv("SOURCE_COMMIT", "a1e1f31a1e1f31a1e1f31a1e1f31a1e1f31a1e1f")
    assert Settings().git_sha == "a1e1f31a1e1f31a1e1f31a1e1f31a1e1f31a1e1f"


def test_explicit_git_sha_wins_over_source_commit(monkeypatch):
    monkeypatch.setenv("OCELLIO_GIT_SHA", "explicit")
    monkeypatch.setenv("SOURCE_COMMIT", "from-coolify")
    assert Settings().git_sha == "explicit"


def test_git_sha_unknown_without_any_source(monkeypatch):
    monkeypatch.delenv("OCELLIO_GIT_SHA", raising=False)
    monkeypatch.delenv("SOURCE_COMMIT", raising=False)
    assert Settings().git_sha == "unknown"


def test_coolify_compose_never_references_source_commit():
    # A ${SOURCE_COMMIT} reference makes Coolify's compose parser store a
    # SOURCE_COMMIT variable (firstOrCreate), and a stored variable shadows the
    # per-deploy value from then on — /health froze on 3bfd69a that way.
    compose = (REPO / "deploy" / "coolify" / "docker-compose.yml").read_text()
    assert "$SOURCE_COMMIT" not in compose
    assert "${SOURCE_COMMIT" not in compose


def test_dockerfile_does_not_bake_git_sha():
    # An image-level OCELLIO_GIT_SHA (even "unknown") would outrank the runtime
    # SOURCE_COMMIT and hide the deployed commit.
    assert "OCELLIO_GIT_SHA" not in (REPO / "Dockerfile").read_text()
