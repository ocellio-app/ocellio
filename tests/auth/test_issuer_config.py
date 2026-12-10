"""koseki S1-07: the issuer settings. Off without the issuer URL; with it, a
complete configuration with an explicit ceiling — never "all" by accident."""
from __future__ import annotations

import pytest

from ocellio.auth.issuer_config import IssuerConfigError, load_issuer_config
from ocellio.settings import Settings

FULL = {"identity_issuer_url": "https://koseki.example",
        "identity_client_id": "ocellio", "identity_client_secret": "ksk_x",
        "identity_owner_email": "owner@x.test", "identity_ceiling_permission": "write",
        "identity_ceiling_contexts": "dev, lab", "identity_ceiling_kinds": "*"}


def _settings(**kw) -> Settings:
    return Settings(**{**FULL, **kw})


def test_off_without_the_issuer_url():
    assert load_issuer_config(Settings()) is None
    assert load_issuer_config(_settings(identity_issuer_url="")) is None


def test_a_complete_configuration():
    cfg = load_issuer_config(_settings())
    assert cfg.issuer == "https://koseki.example" and cfg.client_id == "ocellio"
    assert cfg.ceiling.permission == "write"
    assert cfg.ceiling.contexts == ["dev", "lab"] and cfg.ceiling.kinds is None   # "*"


@pytest.mark.parametrize("missing", ["identity_client_id", "identity_client_secret",
                                     "identity_owner_email", "identity_ceiling_permission",
                                     "identity_ceiling_contexts", "identity_ceiling_kinds"])
def test_every_value_is_required(missing):
    with pytest.raises(IssuerConfigError) as exc:
        load_issuer_config(_settings(**{missing: ""}))
    assert missing.upper() in str(exc.value).replace("OCELLIO_", "")


@pytest.mark.parametrize("contexts", [",", " , ", "dev,,lab", "dev,*"])
def test_an_empty_list_never_means_all(contexts):
    with pytest.raises(IssuerConfigError):
        load_issuer_config(_settings(identity_ceiling_contexts=contexts))


@pytest.mark.parametrize("permission", ["admin", "all", "Write"])
def test_the_ceiling_is_read_or_write_never_admin(permission):
    with pytest.raises(IssuerConfigError):
        load_issuer_config(_settings(identity_ceiling_permission=permission))


@pytest.mark.parametrize("url", ["http://koseki.example", "https://koseki.example/path",
                                 "https://koseki.example?x=1", "koseki.example",
                                 "https://user@koseki.example"])
def test_the_issuer_is_an_https_origin(url):
    with pytest.raises(IssuerConfigError):
        load_issuer_config(_settings(identity_issuer_url=url))


def test_http_only_on_the_local_machine_for_the_mock():
    assert load_issuer_config(
        _settings(identity_issuer_url="http://localhost:4010/")).issuer == "http://localhost:4010"


def test_the_token_prefix_defaults_to_kst_and_never_overlaps_own_tokens():
    assert load_issuer_config(_settings()).token_prefix == "kst_"
    for prefix in ("pt_", "ot_", "or_", "st_", "p", "pt"):
        with pytest.raises(IssuerConfigError):
            load_issuer_config(_settings(identity_token_prefix=prefix))
