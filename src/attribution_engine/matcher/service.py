"""the matcher domain flow, kept out of the broker handlers so it is thin to read and easy to test.

the consumer (consumer.py) only decodes a message and calls one of these. everything here depends on
the store protocols and the fan-out trigger, not on faststream, so it runs against fakes with no broker
and no database.

the three entry points mirror the three ingest records:
- process_install: score a fresh install, and on a web verdict replay the device's buffered events
- process_click: record the click, then re-attribute any install it arrived too late for
- process_event: try the event-triggered fan-out for one in-app event

the matcher -> conversions dependency (fire_for_*, Publisher) is the inline (A1) fan-out design, the same
one the handlers carried before, just moved here.
"""

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Self

from ..config import MatcherSettings
from ..conversions.build import InAppEvent
from ..conversions.store import TriggerStore
from ..conversions.trigger import Publisher, fire_for_event, fire_for_settled_install
from ..messaging.ingest.schemas import ClickIn, EventIn, InstallIn
from .fingerprint import Fingerprint, install_fingerprint, parse_click
from .models import Verdict
from .scoring import Attribution, build_gates, build_scorers
from .scoring import attribute as _attribute
from .store import MatchStore, SettledInstall
from .strategies import Gate, Scorer

logger = logging.getLogger("attribution.matcher")


@dataclass(frozen=True)
class AttributionPolicy:
    """the config-derived knobs scoring needs, bundled so the flow passes one thing instead of six.
    built once from settings, then reused for every install and re-attribution."""

    gates: list[Gate]
    scorers: list[Scorer]
    window: timedelta
    threshold: float
    margin: float
    recency: timedelta

    @classmethod
    def from_settings(cls, m: MatcherSettings) -> Self:
        return cls(
            gates=build_gates(m),
            scorers=build_scorers(m),
            window=timedelta(hours=m.attribution_window_hours),
            threshold=m.match_threshold,
            margin=m.match_margin,
            recency=timedelta(hours=m.recency_tiebreak_hours),
        )

    def attribute(self, install: Fingerprint, candidates: list[Fingerprint]) -> Attribution:
        """score the candidate clicks against the install and derive the verdict."""
        return _attribute(
            install, candidates, self.gates, self.scorers, self.threshold, self.margin, recency_margin=self.recency
        )


async def _attribute_claimed(
    install: Fingerprint, match_store: MatchStore, policy: AttributionPolicy
) -> Attribution:
    """attribute under first-claim-wins exclusivity: a web verdict only stands on a click this
    install can claim. candidate_clicks already excludes clicks other installs own; this closes the
    race between fetch and claim - if a would-be winner was taken in that gap, drop it and re-score.
    organic and ambiguous claim nothing. bounded by the candidate count (one drop per loop)."""
    candidates = await match_store.candidate_clicks(install, policy.window)
    lost: set[str] = set()
    while True:
        pool = [c for c in candidates if c.id not in lost] if lost else candidates
        result = policy.attribute(install, pool)
        winner = result.winning_click_id
        if result.verdict != Verdict.WEB or winner is None:
            return result
        if await match_store.claim_click(install.id, winner):
            return result
        lost.add(winner)  # another install got it first, re-score without it


async def process_install(
    install: InstallIn,
    match_store: MatchStore,
    conv_store: TriggerStore,
    publisher: Publisher,
    policy: AttributionPolicy,
) -> None:
    """record the install fingerprint, attribute it against its candidate clicks, write the verdict.
    all of an install's clicks precede it, so at arrival the candidate set is complete bar clicks still
    in flight (those revise it later via process_click)."""
    fp = install_fingerprint(
        install.install_id, install.ts, install.platform, install.os_version, install.device_model, install.ip
    )
    await match_store.save_install(fp)
    result = await _attribute_claimed(fp, match_store, policy)
    await match_store.save_attribution(install.install_id, result)
    if result.verdict == Verdict.WEB:
        # settled web, so replay any events already stored for its device (later events come via process_event).
        # redundant on a duplicate install delivery but dedupe-safe via the stable event_id.
        await fire_for_settled_install(install.install_id, publisher, conv_store)


async def process_click(
    click: ClickIn,
    match_store: MatchStore,
    conv_store: TriggerStore,
    publisher: Publisher,
    policy: AttributionPolicy,
) -> None:
    """record the click fingerprint, then re-attribute any install it belongs to but arrived too late for.
    unless the click is late, settled_installs_for is empty and the loop is a no-op."""
    fp = parse_click(click.click_id, click.ts, click.ip, click.user_agent)
    await match_store.save_click(fp)
    if fp.is_bot:
        return  # synthetic traffic never attributes
    for settled in await match_store.settled_installs_for(fp, policy.window):
        await _reattribute(settled, click.click_id, match_store, conv_store, publisher, policy)


async def _reattribute(
    settled: SettledInstall,
    late_click_id: str,
    match_store: MatchStore,
    conv_store: TriggerStore,
    publisher: Publisher,
    policy: AttributionPolicy,
) -> None:
    """re-score one already-settled install now that a late click joined its candidate set.
    only a real change is appended, and only a fresh flip into web fans out."""
    result = await _attribute_claimed(settled.install, match_store, policy)  # candidate set now includes the late click
    if (result.verdict, result.winning_click_id) == (settled.verdict, settled.winning_click_id):
        return  # unchanged decision, nothing to append
    await match_store.save_attribution(settled.install.id, result)
    logger.info(
        "re-attributed install=%s %s->%s winner=%s (late click=%s)",
        settled.install.id,
        settled.verdict.value,
        result.verdict.value,
        result.winning_click_id,
        late_click_id,
    )
    if result.verdict == Verdict.WEB and settled.verdict != Verdict.WEB:
        # this late click just settled the install web, replay its already-stored events
        await fire_for_settled_install(settled.install.id, publisher, conv_store)
    # NOTE(attribution retraction): a flip AWAY from web cannot un-send a conversion the networks already
    # dedup-accepted, they expose no delete. documented limitation, web-ward flips are the common case.


async def process_event(event: EventIn, conv_store: TriggerStore, publisher: Publisher) -> None:
    """the event-triggered half of the fan-out join: fan out now if the device's install is already web
    and the event is in the forward window, otherwise it stays stored and a later web flip replays it."""
    attribution = await conv_store.device_attribution(event.device_id)
    in_app = InAppEvent(
        event_id=event.event_id,
        device_id=event.device_id,
        event_name=event.event_name,
        ts=event.ts,
        revenue=event.revenue,
        currency=event.currency,
        properties=event.properties or {},
    )
    await fire_for_event(in_app, attribution, publisher, conv_store)
