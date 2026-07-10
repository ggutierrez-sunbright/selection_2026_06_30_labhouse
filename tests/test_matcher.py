"""matcher unit tests: UA parsing, gates, scorers, and verdict derivation. no db."""

from datetime import UTC, datetime, timedelta

import pytest

from attribution_engine.config import MatcherSettings
from attribution_engine.matcher.fingerprint import Fingerprint, install_fingerprint, parse_click
from attribution_engine.matcher.models import Platform, Verdict
from attribution_engine.matcher.scoring import attribute, build_gates, build_scorers, score_candidate
from attribution_engine.matcher.strategies import (
    BotGate,
    Candidate,
    DeviceModelScorer,
    FutureClickGate,
    IpScorer,
    OsVersionScorer,
    PlatformGate,
    TimeWindowGate,
)

T0 = datetime(2026, 3, 31, 18, 0, tzinfo=UTC)

IOS_SAFARI = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.3 Mobile/15E148 Safari/604.1"  # noqa: E501
IOS_INSTAGRAM = (
    "Instagram 421.1.6.39.52 (iPhone18,2; iOS 26_4; en_US; en; scale=3.00; 1320x2868; 910922286) AppleWebKit/420+"
)
ANDROID = "Mozilla/5.0 (Linux; Android 16; SM-A166U Build/BP2A) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/1 Mobile Safari/537.36"  # noqa: E501
IOS_DARWIN = "Instagram/946530071 CFNetwork/3860.500.112 Darwin/25.4.0"  # native app UA, no "iOS xx" token
DESKTOP = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36"
)
BOT_SPIDER = "meta-externalads/1.1 (+https://developers.facebook.com/docs/sharing/webmasters/crawler)"
BOT_HTTP = "okhttp/4.9.1"


# ---- fingerprint / UA parsing ----


def test_parse_ios_safari_platform_and_os() -> None:
    fp = parse_click("c", T0, "ip", IOS_SAFARI)
    assert fp.platform == Platform.IOS
    assert fp.os_major == 18
    assert not fp.is_bot


def test_parse_instagram_extracts_device_model() -> None:
    fp = parse_click("c", T0, "ip", IOS_INSTAGRAM)
    assert fp.platform == Platform.IOS
    assert fp.os_version == "26.4"
    assert fp.device_model == "iphone18,2"


def test_parse_ios_darwin_recovers_os_major() -> None:
    # ua-parser gives no "iOS xx" token for CFNetwork/Darwin app UAs; recover major from Darwin.
    fp = parse_click("c", T0, "ip", IOS_DARWIN)
    assert fp.platform == Platform.IOS
    assert fp.os_major == 26  # Darwin 25 -> iOS 26 (year-based renumber ua-parser predates)
    assert not fp.is_bot


def test_parse_android_brand_and_model_normalized() -> None:
    fp = parse_click("c", T0, "ip", ANDROID)
    assert fp.platform == Platform.ANDROID
    assert fp.os_major == 16
    assert fp.device_brand == "samsung"
    assert fp.device_model == "sm-a166u"


def test_desktop_is_other_platform() -> None:
    assert parse_click("c", T0, "ip", DESKTOP).platform == Platform.OTHER


@pytest.mark.parametrize("ua", [BOT_SPIDER, BOT_HTTP, "", None])
def test_bots_and_empty_ua_flagged(ua: str | None) -> None:
    assert parse_click("c", T0, "ip", ua).is_bot


def test_install_android_model_split_on_double_colon() -> None:
    fp = install_fingerprint("i", T0, "android", "16", "samsung::SM-S938U", "ip")
    assert fp.device_brand == "samsung"
    assert fp.device_model == "sm-s938u"
    assert fp.os_major == 16


# ---- gates ----


def _cand(**click_over: object) -> Candidate:
    fields: dict[str, object] = {"id": "c", "event_ts": T0, "platform": Platform.IOS, "ip": "ip"}
    fields.update(click_over)
    click = Fingerprint(**fields)  # type: ignore[arg-type]
    install = Fingerprint(id="i", event_ts=T0 + timedelta(hours=1), platform=Platform.IOS, ip="ip")
    return Candidate(click=click, install=install)


def test_bot_gate_blocks_bots() -> None:
    assert not BotGate().passes(_cand(is_bot=True))
    assert BotGate().passes(_cand(is_bot=False))


def test_platform_gate_requires_equal_known_platforms() -> None:
    assert PlatformGate().passes(_cand())
    assert not PlatformGate().passes(_cand(platform=Platform.ANDROID))
    assert not PlatformGate().passes(_cand(platform=None))


def test_future_click_gate_rejects_click_after_install() -> None:
    future = Candidate(
        click=Fingerprint(id="c", event_ts=T0 + timedelta(hours=2), platform=Platform.IOS),
        install=Fingerprint(id="i", event_ts=T0, platform=Platform.IOS),
    )
    assert not FutureClickGate().passes(future)


def test_time_window_gate_bounds_the_join() -> None:
    gate = TimeWindowGate(window=timedelta(hours=24))
    near = Candidate(
        click=Fingerprint(id="c", event_ts=T0, platform=Platform.IOS),
        install=Fingerprint(id="i", event_ts=T0 + timedelta(hours=10), platform=Platform.IOS),
    )
    far = Candidate(
        click=Fingerprint(id="c", event_ts=T0, platform=Platform.IOS),
        install=Fingerprint(id="i", event_ts=T0 + timedelta(hours=48), platform=Platform.IOS),
    )
    assert gate.passes(near)
    assert not gate.passes(far)


# ---- scorers ----


def test_os_version_exact_beats_major_beats_none() -> None:
    scorer = OsVersionScorer(weight=1.0)
    exact = Candidate(
        click=Fingerprint("c", T0, os_version="26.4", os_major=26),
        install=Fingerprint("i", T0, os_version="26.4", os_major=26),
    )
    major = Candidate(
        click=Fingerprint("c", T0, os_version="26.4", os_major=26),
        install=Fingerprint("i", T0, os_version="26.2", os_major=26),
    )
    diff = Candidate(
        click=Fingerprint("c", T0, os_version="18.7", os_major=18),
        install=Fingerprint("i", T0, os_version="26.4", os_major=26),
    )
    assert scorer.score(exact) == 1.0
    assert scorer.score(major) == 0.7
    assert scorer.score(diff) == 0.0


def test_device_model_exact_and_brand_only() -> None:
    scorer = DeviceModelScorer(weight=1.0)
    exact = Candidate(
        click=Fingerprint("c", T0, device_brand="samsung", device_model="sm-a166u"),
        install=Fingerprint("i", T0, device_brand="samsung", device_model="sm-a166u"),
    )
    brand = Candidate(
        click=Fingerprint("c", T0, device_brand="samsung", device_model="sm-a166u"),
        install=Fingerprint("i", T0, device_brand="samsung", device_model="sm-s938u"),
    )
    assert scorer.score(exact) == 1.0
    assert scorer.score(brand) == 0.5


def test_device_model_region_variant_is_near_exact() -> None:
    scorer = DeviceModelScorer(weight=1.0)
    # same galaxy s25 ultra, us-carrier install SKU vs us-unlocked click SKU
    variant = Candidate(
        click=Fingerprint("c", T0, device_brand="samsung", device_model="sm-s938u"),
        install=Fingerprint("i", T0, device_brand="samsung", device_model="sm-s938u1"),
    )
    # different base model, same brand -> only brand credit, not the variant tier
    other = Candidate(
        click=Fingerprint("c", T0, device_brand="samsung", device_model="sm-s938u"),
        install=Fingerprint("i", T0, device_brand="samsung", device_model="sm-s928u"),
    )
    assert scorer.score(variant) == 0.9
    assert scorer.score(other) == 0.5


def test_device_model_ios_hardware_id_maps_to_marketing_name() -> None:
    scorer = DeviceModelScorer(weight=1.0)
    # click UA reports the hardware id, install reports the marketing name: same iphone 17 pro max
    same = Candidate(
        click=Fingerprint("c", T0, platform=Platform.IOS, device_model="iphone18,2"),
        install=Fingerprint("i", T0, platform=Platform.IOS, device_model="iphone17promax"),
    )
    # a different iphone: mapped names disagree, no brand on ios -> no signal
    diff = Candidate(
        click=Fingerprint("c", T0, platform=Platform.IOS, device_model="iphone18,2"),
        install=Fingerprint("i", T0, platform=Platform.IOS, device_model="iphone16pro"),
    )
    assert scorer.score(same) == 1.0
    assert scorer.score(diff) == 0.0


def test_ip_scorer_is_binary() -> None:
    scorer = IpScorer(weight=1.0)
    assert scorer.score(_cand()) == 1.0
    assert scorer.score(_cand(ip="other")) == 0.0


# ---- combine + verdict ----

_M = MatcherSettings()


def test_score_candidate_vetoed_by_gate_returns_none() -> None:
    gates = build_gates(_M)
    scorers = build_scorers(_M)
    assert score_candidate(_cand(is_bot=True), gates, scorers) is None


def _click(cid: str, ts: datetime, **over: object) -> Fingerprint:
    return Fingerprint(id=cid, event_ts=ts, platform=Platform.IOS, os_version="26.4", os_major=26, ip="ip", **over)  # type: ignore[arg-type]


def test_attribute_web_single_qualifying() -> None:
    install = Fingerprint("i", T0 + timedelta(hours=1), platform=Platform.IOS, os_version="26.4", os_major=26, ip="ip")
    res = attribute(install, [_click("c", T0)], build_gates(_M), build_scorers(_M), _M.match_threshold, _M.match_margin)
    assert res.verdict == Verdict.WEB
    assert res.winning_click_id == "c"
    assert len(res.edges) == 1


def test_attribute_organic_when_none_qualify() -> None:
    install = Fingerprint("i", T0 + timedelta(hours=1), platform=Platform.IOS, os_version="26.4", os_major=26, ip="ip")
    bot = parse_click("bot", T0, "ip", BOT_SPIDER)
    res = attribute(install, [bot], build_gates(_M), build_scorers(_M), _M.match_threshold, _M.match_margin)
    assert res.verdict == Verdict.ORGANIC
    assert res.edges == ()


def test_attribute_ambiguous_when_two_are_too_close() -> None:
    install = Fingerprint("i", T0 + timedelta(hours=1), platform=Platform.IOS, os_version="26.4", os_major=26, ip="ip")
    # two identical-scoring clicks -> tie within margin -> ambiguous
    res = attribute(
        install,
        [_click("c2", T0 + timedelta(minutes=5)), _click("c1", T0)],
        build_gates(_M),
        build_scorers(_M),
        _M.match_threshold,
        _M.match_margin,
    )
    assert res.verdict == Verdict.AMBIGUOUS
    assert res.winning_click_id is None
    # deterministic order: equal confidence -> earliest click first
    assert [e.click_id for e in res.edges] == ["c1", "c2"]


def test_attribute_recency_tiebreak_credits_last_touch() -> None:
    install = Fingerprint("i", T0 + timedelta(hours=2), platform=Platform.IOS, os_version="26.4", os_major=26, ip="ip")
    # two clicks tie on confidence but are 90min apart (both within the 2h window) -> last-touch picks the recent one
    res = attribute(
        install,
        [_click("old", T0 + timedelta(minutes=10)), _click("recent", T0 + timedelta(minutes=100))],
        build_gates(_M),
        build_scorers(_M),
        _M.match_threshold,
        _M.match_margin,
        recency_margin=timedelta(hours=1),
    )
    assert res.verdict == Verdict.WEB
    assert res.winning_click_id == "recent"


def test_attribute_recency_tiebreak_keeps_near_simultaneous_ambiguous() -> None:
    install = Fingerprint("i", T0 + timedelta(hours=2), platform=Platform.IOS, os_version="26.4", os_major=26, ip="ip")
    # tied clicks only 5min apart (both within the 2h window) -> inside the recency margin -> still ambiguous
    res = attribute(
        install,
        [_click("c1", T0 + timedelta(minutes=10)), _click("c2", T0 + timedelta(minutes=15))],
        build_gates(_M),
        build_scorers(_M),
        _M.match_threshold,
        _M.match_margin,
        recency_margin=timedelta(hours=1),
    )
    assert res.verdict == Verdict.AMBIGUOUS
    assert res.winning_click_id is None
