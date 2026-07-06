"""scorers: weighted [0, 1] signals. combined into the candidate's confidence."""

# i know re is notoriously bad for performance, but this is a compromise i'm willing to make at this stage
import re
from dataclasses import dataclass

from ..apple_devices import canonical_model
from .base import Candidate

# samsung SM code = "sm-" + series letter(s) + model digits, then a region/carrier suffix
# (u = us unlocked, u1 = us carrier, b = intl, w = canada, n = korea, ...). the same physical
# model reports different suffixes across the click UA and the install SDK, so we compare the
# suffix-stripped base (sm-s938u1 / sm-s938b -> sm-s938) as a near-exact signal.
_SAMSUNG_BASE = re.compile(r"^(sm-[a-z]+\d+)")


def _base_model(model: str | None) -> str | None:
    """the region/carrier-agnostic base of a model, or the model unchanged if it has none."""
    if not model:
        return None
    m = _SAMSUNG_BASE.match(model)
    return m.group(1) if m else model


@dataclass(frozen=True, slots=True)
class OsVersionScorer:
    """os version agreement. the reliable cross-signal.

    the os can change between click and install (user updates), so a major match already
    scores well; exact version is a bonus. no major match -> no credit.
    """

    weight: float
    name: str = "os_version"

    def score(self, c: Candidate) -> float:
        click, install = c.click, c.install
        if click.os_major is None or install.os_major is None:
            return 0.0
        if click.os_major != install.os_major:
            return 0.0
        if click.os_version and install.os_version and click.os_version == install.os_version:
            return 1.0
        return 0.7


@dataclass(frozen=True, slots=True)
class DeviceModelScorer:
    """device agreement. matches on android (SM codes align) and on ios once the UA carries
    a hardware id (in-app browsers do; bare Safari does not).

    exact model match is full credit; same base model but a different region/carrier variant
    (sm-s938u vs sm-s938u1) is near-full; same brand only is partial; nothing comparable is 0
    (ios bare "iphone" vs a marketing model just yields no signal, not a penalty). the click's
    ios hardware id (iphone18,2) is mapped onto the install's marketing name (iphone17promax)
    before comparison so the two sides share a form.
    """

    weight: float
    name: str = "device_model"

    def score(self, c: Candidate) -> float:
        click, install = c.click, c.install
        cm, im = canonical_model(click.device_model), canonical_model(install.device_model)
        if cm and im:
            if cm == im:
                return 1.0
            if _base_model(cm) == _base_model(im):
                return 0.9
        if click.device_brand and install.device_brand and click.device_brand == install.device_brand:
            return 0.5
        return 0.0


@dataclass(frozen=True, slots=True)
class IpScorer:
    """ip agreement. a weak tiebreak: same phone often same ip, but NAT/shared inflate it."""

    weight: float
    name: str = "ip"

    def score(self, c: Candidate) -> float:
        click, install = c.click, c.install
        return 1.0 if click.ip and install.ip and click.ip == install.ip else 0.0
