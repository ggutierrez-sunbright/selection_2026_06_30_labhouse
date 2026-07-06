"""normalize a click (parse its UA) and an install into one comparable Fingerprint.

the whole matching problem is that a click carries a user_agent and an install carries
device_model + os_version + platform. we parse the UA and normalize both sides to the
same shape so the strategies can compare field to field.

signal reality (measured against data/):
- platform + os_version are the reliable cross-signals (install "26.3.1" ~ UA "iOS 26.3").
- device_model matches on android (install "samsung::SM-S938U" ~ UA brand+model SM-S938U)
  but not on ios (install "iPhone17ProMax" marketing name vs UA "iPhone" / "iPhone18,2").
- ip is a weak tiebreak (shared/NAT).
"""

import re
from dataclasses import dataclass
from datetime import datetime

from ua_parser import parse

from .models import Platform


@dataclass(frozen=True, slots=True)
class Fingerprint:
    """the comparable shape, built from either a click (UA) or an install."""

    id: str
    event_ts: datetime
    platform: str | None = None
    os_family: str | None = None
    os_version: str | None = None
    os_major: int | None = None
    device_brand: str | None = None
    device_model: str | None = None
    ip: str | None = None
    is_bot: bool = False


# non-browser / crawler agents that ua-parser leaves fully empty (okhttp, Go-http-client,
# python-requests, curl, ...) still reach here; we treat "no os and no device" as a bot.
_BOT_DEVICE_FAMILIES = {"Spider"}

# native iOS app UAs (Instagram/Facebook: "Instagram/... CFNetwork/... Darwin/25.4.0") carry
# no "iOS xx" token - only the Darwin kernel version. ua-parser maps older Darwins but not 25
# (ios renumbered to year-based "26"), so those clicks lose the os signal without this fallback.
# only the major is recoverable: Darwin's minor does not track ios' minor. that is enough for
# the os scorer (major agreement earns credit; exact version is only a bonus on top).
_DARWIN_RE = re.compile(r"Darwin/(\d+)\.")
_DARWIN_TO_IOS_MAJOR = {19: 13, 20: 14, 21: 15, 22: 16, 23: 17, 24: 18, 25: 26}


def _os_major(os_version: str | None) -> int | None:
    if not os_version:
        return None
    head = os_version.split(".", 1)[0].strip()
    return int(head) if head.isdigit() else None


def _darwin_ios_major(user_agent: str) -> int | None:
    """recover the ios major from a CFNetwork/Darwin native-app UA with no 'iOS xx' token."""
    m = _DARWIN_RE.search(user_agent)
    return _DARWIN_TO_IOS_MAJOR.get(int(m.group(1))) if m else None


def _norm(value: str | None) -> str | None:
    """lowercase + strip; the normal form both sides are compared in."""
    if value is None:
        return None
    v = value.strip().lower()
    return v or None


def _platform_of(os_family: str | None, device_family: str | None) -> str:
    fam = (os_family or "").lower()
    dev = (device_family or "").lower()
    if "ios" in fam or "ipados" in fam or dev in ("iphone", "ipad", "ipod"):
        return Platform.IOS
    if "android" in fam:
        return Platform.ANDROID
    return Platform.OTHER


def parse_click(click_id: str, event_ts: datetime, ip: str | None, user_agent: str | None) -> Fingerprint:
    """parse a raw click's UA into a Fingerprint, flagging bots."""
    if not user_agent:
        return Fingerprint(id=click_id, event_ts=event_ts, ip=ip, platform=Platform.OTHER, is_bot=True)

    r = parse(user_agent)
    os_family = r.os.family if r.os else None
    device_family = r.device.family if r.device else None
    device_model = r.device.model if r.device else None
    device_brand = r.device.brand if r.device else None

    is_bot = device_family in _BOT_DEVICE_FAMILIES or (r.os is None and r.device is None)

    os_version: str | None = None
    if r.os and r.os.major:
        parts = [r.os.major, r.os.minor, r.os.patch]
        os_version = ".".join(p for p in parts if p)

    platform = _platform_of(os_family, device_family)
    os_major = _os_major(os_version)
    # ios native-app UA that ua-parser left version-less: recover the major from Darwin. gated
    # on ios so a Darwin token on a mac/other UA (already versioned by ua-parser) never applies.
    if os_major is None and platform == Platform.IOS:
        os_major = _darwin_ios_major(user_agent)

    return Fingerprint(
        id=click_id,
        event_ts=event_ts,
        platform=platform,
        os_family=os_family,
        os_version=os_version,
        os_major=os_major,
        device_brand=_norm(device_brand),
        device_model=_norm(device_model),
        ip=ip,
        is_bot=is_bot,
    )


def install_fingerprint(
    install_id: str,
    event_ts: datetime,
    platform: str | None,
    os_version: str | None,
    device_model: str | None,
    ip: str | None,
) -> Fingerprint:
    """normalize an install's structured fields into a Fingerprint (no UA to parse)."""
    brand: str | None = None
    model = device_model
    if device_model and "::" in device_model:
        # android form "samsung::SM-S938U" -> brand + model
        brand, model = device_model.split("::", 1)

    return Fingerprint(
        id=install_id,
        event_ts=event_ts,
        platform=_norm(platform),
        os_version=os_version,
        os_major=_os_major(os_version),
        device_brand=_norm(brand),
        device_model=_norm(model),
        ip=ip,
    )
