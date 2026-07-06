"""gates: a candidate that fails any of these is not a match at all."""

from dataclasses import dataclass
from datetime import timedelta

from .base import Candidate


@dataclass(frozen=True, slots=True)
class BotGate:
    """drop clicks parsed as bots/crawlers (synthetic traffic never attributes)."""

    name: str = "bot"

    def passes(self, c: Candidate) -> bool:
        return not c.click.is_bot


@dataclass(frozen=True, slots=True)
class PlatformGate:
    """an ios install can't come from an android (or desktop) click. both must be known."""

    name: str = "platform"

    def passes(self, c: Candidate) -> bool:
        cp, ip = c.click.platform, c.install.platform
        return cp is not None and ip is not None and cp == ip


@dataclass(frozen=True, slots=True)
class FutureClickGate:
    """a click after the install can't have caused it. reject click_ts > install_ts."""

    name: str = "future_click"

    def passes(self, c: Candidate) -> bool:
        return c.click.event_ts <= c.install.event_ts


@dataclass(frozen=True, slots=True)
class TimeWindowGate:
    """the install must fall within `window` after the click. bounds the join."""

    window: timedelta
    name: str = "time_window"

    def passes(self, c: Candidate) -> bool:
        return c.install.event_ts - c.click.event_ts <= self.window
