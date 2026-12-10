"""koseki S1-07: checking a credential at the identity issuer — discovery,
introspection call, cache (spec §4 point 4) and outage grace (point 5)."""
from __future__ import annotations

import asyncio

import pytest

from ._issuer_fake import CLIENT_ID, CLIENT_SECRET, ISSUER, SETUP, SUB, Clock, FakeIssuer, \
    basic_parts, runtime
from ocellio.auth.issuer import ACTIVE_TTL, GRACE, INACTIVE_TTL, MAX_PAUSE, OUTAGE_PAUSE, \
    IssuerDenied

TOKEN = "kst_test-misty-a"


@pytest.mark.asyncio
async def test_introspection_is_a_basic_post_with_the_token_in_the_form_body():
    fake = FakeIssuer()
    fake.active(TOKEN)
    rt = runtime(fake)
    verdict = await rt.check(TOKEN)
    req = fake.introspections[0]
    assert req.method == "POST" and str(req.url) == f"{ISSUER}/oauth/introspect"
    assert basic_parts(req) == (CLIENT_ID, CLIENT_SECRET)          # form-urlencoded parts
    assert req.headers["content-type"] == "application/x-www-form-urlencoded"
    assert req.content.decode() == "token=kst_test-misty-a" and TOKEN not in str(req.url)
    assert (verdict.via, verdict.identity.subject, verdict.identity.name,
            verdict.identity.setup_id) == ("issuer", SUB, "misty", SETUP)
    await rt.aclose()


@pytest.mark.asyncio
async def test_active_result_is_cached_at_most_60_seconds():
    fake, clock = FakeIssuer(), Clock()
    fake.active(TOKEN)
    rt = runtime(fake, clock=clock)
    await rt.check(TOKEN)
    clock.advance(ACTIVE_TTL - 1)
    assert (await rt.check(TOKEN)).via == "cache" and len(fake.introspections) == 1
    clock.advance(2)
    assert (await rt.check(TOKEN)).via == "issuer" and len(fake.introspections) == 2
    await rt.aclose()


@pytest.mark.asyncio
async def test_inactive_result_is_cached_at_most_10_seconds_and_answers_401():
    fake, clock = FakeIssuer(), Clock()
    fake.inactive(TOKEN)
    rt = runtime(fake, clock=clock)
    with pytest.raises(IssuerDenied) as first:
        await rt.check(TOKEN)
    assert first.value.status == 401 and first.value.code == "credential_inactive"
    assert ISSUER in first.value.message                       # points to the issuer
    clock.advance(INACTIVE_TTL - 1)
    with pytest.raises(IssuerDenied):
        await rt.check(TOKEN)
    assert len(fake.introspections) == 1
    clock.advance(2)
    fake.active(TOKEN)
    assert (await rt.check(TOKEN)).via == "issuer"
    await rt.aclose()


@pytest.mark.parametrize("mode", ["down", "500", "429"])
@pytest.mark.asyncio
async def test_outage_bridges_a_credential_seen_active_up_to_five_minutes(mode):
    fake, clock = FakeIssuer(), Clock()
    fake.active(TOKEN)
    rt = runtime(fake, clock=clock)
    await rt.check(TOKEN)
    fake.mode = mode
    clock.advance(GRACE - 1)
    assert (await rt.check(TOKEN)).via == "grace"
    clock.advance(2)                                    # 5 min after the last good check
    with pytest.raises(IssuerDenied) as late:
        await rt.check(TOKEN)
    assert late.value.status == 503 and late.value.domain_code == "issuer_unavailable"
    await rt.aclose()


@pytest.mark.parametrize("mode", ["down", "500", "429"])
@pytest.mark.asyncio
async def test_outage_without_an_earlier_active_result_is_503_not_401(mode):
    fake = FakeIssuer()
    fake.active(TOKEN)
    fake.mode = mode
    rt = runtime(fake)
    with pytest.raises(IssuerDenied) as exc:
        await rt.check(TOKEN)
    assert exc.value.status == 503 and "unavailable" in exc.value.message
    await rt.aclose()


@pytest.mark.asyncio
async def test_active_false_counts_at_once_and_is_never_bridged():
    fake, clock = FakeIssuer(), Clock()
    fake.active(TOKEN)
    rt = runtime(fake, clock=clock)
    await rt.check(TOKEN)
    clock.advance(ACTIVE_TTL + 1)
    fake.inactive(TOKEN)                               # suspended at the issuer
    with pytest.raises(IssuerDenied) as exc:
        await rt.check(TOKEN)
    assert exc.value.status == 401
    fake.mode = "down"                                 # then the issuer goes down
    clock.advance(INACTIVE_TTL + 1)
    with pytest.raises(IssuerDenied) as after:
        await rt.check(TOKEN)
    assert after.value.status == 503                   # no grace from the old active
    await rt.aclose()


@pytest.mark.parametrize("mode", ["401", "garbage"])
@pytest.mark.asyncio
async def test_issuer_401_or_a_broken_answer_is_a_config_error_without_grace(mode):
    fake, clock = FakeIssuer(), Clock()
    fake.active(TOKEN)
    rt = runtime(fake, clock=clock)
    await rt.check(TOKEN)
    clock.advance(ACTIVE_TTL + 1)                      # well inside the grace window
    fake.mode = mode
    with pytest.raises(IssuerDenied) as exc:
        await rt.check(TOKEN)
    assert exc.value.status == 503 and exc.value.code == "issuer_misconfigured"
    await rt.aclose()


@pytest.mark.asyncio
async def test_an_answer_naming_another_issuer_is_refused():
    fake = FakeIssuer()
    fake.active(TOKEN)
    fake.answers[TOKEN]["iss"] = "https://other.test"
    rt = runtime(fake)
    with pytest.raises(IssuerDenied) as exc:
        await rt.check(TOKEN)
    assert exc.value.code == "issuer_misconfigured"
    await rt.aclose()


@pytest.mark.asyncio
async def test_before_discovery_issuer_credentials_get_503():
    fake = FakeIssuer()
    fake.active(TOKEN)
    rt = runtime(fake, discovered=False)
    with pytest.raises(IssuerDenied) as exc:
        await rt.check(TOKEN)
    assert exc.value.status == 503 and fake.introspections == []
    await rt.aclose()


@pytest.mark.parametrize("mode", ["wrong_issuer", "foreign_endpoint", "down"])
@pytest.mark.asyncio
async def test_discovery_refuses_a_document_it_cannot_trust(mode):
    fake = FakeIssuer()
    fake.discovery_mode = mode
    rt = runtime(fake, discovered=False)
    assert await rt.discover() is False and rt.introspection_endpoint is None
    await rt.aclose()


@pytest.mark.asyncio
async def test_discovery_retries_in_the_background_until_it_succeeds():
    fake = FakeIssuer()
    fake.discovery_mode = "down"
    rt = runtime(fake, discovered=False)
    task = asyncio.create_task(rt.discover_forever(first_delay=0.01, max_delay=0.02))
    await asyncio.sleep(0.05)
    assert rt.introspection_endpoint is None and fake.discoveries >= 2
    fake.discovery_mode = "ok"
    for _ in range(50):
        if rt.introspection_endpoint:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    assert rt.introspection_endpoint == f"{ISSUER}/oauth/introspect"
    await rt.aclose()


@pytest.mark.asyncio
async def test_the_cache_key_is_a_hash_never_the_token():
    fake = FakeIssuer()
    fake.active(TOKEN)
    rt = runtime(fake)
    await rt.check(TOKEN)
    assert TOKEN not in repr(dict(rt._entries)) and all(len(k) == 64 for k in rt._entries)
    assert CLIENT_SECRET not in repr(rt.config)
    await rt.aclose()


@pytest.mark.asyncio
async def test_after_an_outage_the_issuer_is_asked_again_and_paused_calls_do_not_extend():
    """Review a116 (blocker): a call during the pause must not push it out."""
    fake, clock = FakeIssuer(), Clock()
    fake.active(TOKEN)
    rt = runtime(fake, clock=clock)
    await rt.check(TOKEN)
    clock.advance(ACTIVE_TTL + 1)
    fake.mode = "down"
    assert (await rt.check(TOKEN)).via == "grace"           # the real failed call
    for _ in range(3):                                       # calls inside the pause
        clock.advance(OUTAGE_PAUSE / 4)
        assert (await rt.check(TOKEN)).via == "grace"
    assert len(fake.introspections) == 2                     # nobody asked while paused
    fake.mode = "ok"
    clock.advance(OUTAGE_PAUSE / 4 + 0.1)                    # 5 s after the failed call
    assert (await rt.check(TOKEN)).via == "issuer" and len(fake.introspections) == 3
    await rt.aclose()


@pytest.mark.asyncio
async def test_a_429_pauses_for_its_retry_after_capped_at_a_minute():
    fake, clock = FakeIssuer(), Clock()
    fake.active(TOKEN)
    rt = runtime(fake, clock=clock)
    fake.mode = "429"
    fake.retry_after = "30"
    with pytest.raises(IssuerDenied):
        await rt.check(TOKEN)
    fake.mode = "ok"
    clock.advance(29)
    with pytest.raises(IssuerDenied):                        # still paused
        await rt.check(TOKEN)
    clock.advance(2)
    assert (await rt.check(TOKEN)).via == "issuer"
    fake.mode, fake.retry_after = "429", "86400"
    clock.advance(ACTIVE_TTL + 1)
    await rt.check(TOKEN)                                    # grace, pause capped
    fake.mode = "ok"
    clock.advance(MAX_PAUSE + 1)
    assert (await rt.check(TOKEN)).via == "issuer"
    await rt.aclose()


@pytest.mark.asyncio
async def test_after_an_issuer_401_no_grace_until_the_key_works_again():
    fake, clock = FakeIssuer(), Clock()
    fake.active(TOKEN)
    rt = runtime(fake, clock=clock)
    await rt.check(TOKEN)
    clock.advance(ACTIVE_TTL + 1)
    fake.mode = "401"
    with pytest.raises(IssuerDenied):
        await rt.check(TOKEN)
    fake.mode = "429"                                        # koseki: too_many_failures
    with pytest.raises(IssuerDenied) as exc:
        await rt.check(TOKEN)
    assert exc.value.status == 503                           # no grace after a 401
    fake.mode = "ok"
    clock.advance(OUTAGE_PAUSE + 1)
    assert (await rt.check(TOKEN)).via == "issuer"
    await rt.aclose()


@pytest.mark.parametrize("token,ok", [
    ("kst_mock-misty", True), ("pt_abc", False), ("ot_abc", False), ("or_abc", False),
    ("st_abc", False), ("sh_abc", False), ("whk_abc", False), ("random", False),
    ("kst_" + "a" * 2045, False), ("kst_bad token", False)])
def test_only_tokens_that_can_be_the_issuers_are_ever_sent(token, ok):
    assert runtime(FakeIssuer()).handles(token) is ok
