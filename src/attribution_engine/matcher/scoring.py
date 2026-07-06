"""combine strategies into a confidence, then derive the verdict from threshold + margin.

pure and deterministic: no db, no clock. the same candidates always produce the same
verdict and the same tiebreak order, so replays never flip a stored result.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from ..config import MatcherSettings
from .fingerprint import Fingerprint
from .models import Verdict
from .strategies import (
    BotGate,
    Candidate,
    DeviceModelScorer,
    FutureClickGate,
    Gate,
    IpScorer,
    OsVersionScorer,
    PlatformGate,
    Scorer,
    TimeWindowGate,
)


@dataclass(frozen=True, slots=True)
class ScoredEdge:
    click_id: str
    event_ts: datetime
    confidence: float


@dataclass(frozen=True, slots=True)
class Attribution:
    verdict: Verdict
    winning_click_id: str | None
    edges: tuple[ScoredEdge, ...]  # qualifying candidates to persist (empty for organic)


def score_candidate(c: Candidate, gates: list[Gate], scorers: list[Scorer]) -> float | None:
    """weighted-average confidence, or None if any gate disqualifies the candidate."""
    if not all(g.passes(c) for g in gates):
        return None
    total_weight = sum(s.weight for s in scorers)
    if total_weight == 0:
        return 0.0
    return sum(s.weight * s.score(c) for s in scorers) / total_weight


def attribute(
    install: Fingerprint,
    clicks: list[Fingerprint],
    gates: list[Gate],
    scorers: list[Scorer],
    threshold: float,
    margin: float,
    recency_margin: timedelta | None = None,
) -> Attribution:
    """score every candidate click against the install and derive the verdict.

    web = best qualifies and clearly beats the second (by >= margin) or is the only one,
      or (when recency_margin is set) the confidence tie is broken by last-touch.
    ambiguous = several qualify, too close on confidence, and recency can't separate them.
    organic = none qualify.

    recency_margin: when set, a would-be-ambiguous confidence tie is resolved to the most
      recent click if it precedes the runner-up in the tied set by at least this long. clicks
      closer together than this stay ambiguous. None keeps the pure confidence-only verdict.
    """
    scored = [
        ScoredEdge(click.id, click.event_ts, confidence)
        for click in clicks
        if (confidence := score_candidate(Candidate(click=click, install=install), gates, scorers)) is not None
        and confidence >= threshold
    ]
    # deterministic order: best confidence first, then earliest click, then id (section 2).
    scored.sort(key=lambda e: (-e.confidence, e.event_ts, e.click_id))

    if not scored:
        return Attribution(Verdict.ORGANIC, None, ())

    best = scored[0]
    if len(scored) == 1 or (best.confidence - scored[1].confidence) >= margin:
        return Attribution(Verdict.WEB, best.click_id, tuple(scored))

    if recency_margin is not None:
        # confidence tie: credit the most recent click (last-touch) if it clearly leads the
        # rest of the tied set in time. the tied set is everything within margin of best.
        tied = sorted(
            (e for e in scored if (best.confidence - e.confidence) < margin),
            key=lambda e: e.event_ts,
            reverse=True,
        )
        if len(tied) == 1 or (tied[0].event_ts - tied[1].event_ts) >= recency_margin:
            return Attribution(Verdict.WEB, tied[0].click_id, tuple(scored))

    return Attribution(Verdict.AMBIGUOUS, None, tuple(scored))


def build_gates(matcher: MatcherSettings) -> list[Gate]:
    return [
        BotGate(),
        PlatformGate(),
        FutureClickGate(),
        TimeWindowGate(window=timedelta(hours=matcher.attribution_window_hours)),
    ]


def build_scorers(matcher: MatcherSettings) -> list[Scorer]:
    return [
        OsVersionScorer(weight=matcher.weight_os_version),
        DeviceModelScorer(weight=matcher.weight_device_model),
        IpScorer(weight=matcher.weight_ip),
    ]
