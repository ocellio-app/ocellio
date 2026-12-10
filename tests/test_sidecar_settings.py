import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sidecar" / "src"))
from ocellio_sidecar.settings import resolve_device, SidecarSettings  # noqa: E402


@pytest.mark.parametrize("requested,cuda,mps,expected", [
    ("auto", True, False, "cuda"),
    ("auto", False, True, "mps"),
    ("auto", False, False, "cpu"),
    ("cpu", True, True, "cpu"),     # explicit wins
    ("cuda", False, False, "cuda"),
])
def test_resolve_device(requested, cuda, mps, expected):
    assert resolve_device(requested, cuda, mps) == expected


def test_settings_reads_env(monkeypatch):
    monkeypatch.setenv("OCELLIO_SIDECAR_PORT", "9999")
    monkeypatch.setenv("OCELLIO_SIDECAR_EMBED_MODEL", "custom/model")
    s = SidecarSettings()
    assert s.port == 9999
    assert s.embed_model == "custom/model"


def test_enable_rerank_default_and_env(monkeypatch):
    assert SidecarSettings().enable_rerank is True
    monkeypatch.setenv("OCELLIO_SIDECAR_ENABLE_RERANK", "false")
    assert SidecarSettings().enable_rerank is False
