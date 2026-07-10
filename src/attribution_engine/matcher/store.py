"""persistence contract for the matcher. the DB layer implements ``MatchStore``; the consumer
and the attribution flow depend only on this protocol, so the matching logic stays pure and
unit-testable without a database.

the two lookup methods are duals - they bound the same click<->install join from each side:

- ``candidate_clicks``: given a fresh install, the earlier clicks that could have caused it.
  this is the forward path (install arrives, look back at clicks).
- ``settled_installs_for``: given a click, the already-recorded installs whose window could
  contain it. this is the backward path that makes out-of-order clicks recoverable - a click
  delivered after its install still has a ``ts`` before the install, so it belongs to that
  install's candidate set and must be able to revise a verdict already written.

both are keyed on ``event_ts`` (not arrival time) and on platform, exactly like the gates.
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from .fingerprint import Fingerprint
from .models import Verdict
from .scoring import Attribution


@dataclass(frozen=True, slots=True)
class SettledInstall:
    """an install already scored once, with the verdict currently on record.

    carries enough to detect a change on re-attribution: if a re-run produces a different
    verdict or a different winning click, the record (and any downstream delivery) is stale.
    """

    install: Fingerprint
    verdict: Verdict
    winning_click_id: str | None


class MatchStore(Protocol):
    """what the matcher needs from persistence. implemented by the DB layer (TODO)."""

    async def save_click(self, click: Fingerprint) -> None:
        """persist a click fingerprint. idempotent on click id (redelivery-safe)."""
        ...

    async def save_install(self, install: Fingerprint) -> None:
        """persist an install fingerprint. idempotent on install id (redelivery-safe)."""
        ...

    async def candidate_clicks(self, install: Fingerprint, window: timedelta) -> list[Fingerprint]:
        """clicks on the same platform with ``event_ts`` in ``[install.ts - window, install.ts]``.

        the coarse candidate key (platform + time window, and ideally model/os_major) lives in
        this query so the strategies only ever see a small, relevant set - not the whole table.

        excludes clicks already claimed by a *different* install (first-claim-wins exclusivity):
        a click credits at most one install, so a click another install already won is not a
        candidate here. a click this install itself holds stays in the set, so re-attribution can
        keep it.
        """
        ...

    async def claim_click(self, install_id: str, click_id: str) -> bool:
        """atomically claim a click for an install under first-claim-wins exclusivity.

        returns True if this install now holds the click (a fresh claim, or it already held it),
        False if a different install got there first. the caller drops a lost click and re-derives,
        so a web verdict only ever stands on a click it truly owns. idempotent: re-claiming a click
        you already hold returns True and changes nothing.
        """
        ...

    async def settled_installs_for(self, click: Fingerprint, window: timedelta) -> list[SettledInstall]:
        """installs on the same platform whose window could contain this click:
        ``install.event_ts`` in ``[click.ts, click.ts + window]``. the set a late click may
        revise. empty for the common case where the click arrived before its install."""
        ...

    async def save_attribution(self, install_id: str, result: Attribution) -> None:
        """record the current verdict and its qualifying edges for an install. a later click can change
        an install's verdict, so callers may invoke this more than once for one install with a different
        result, and the latest call wins.

        also reconciles the install's click claims to its current winner: a non-web verdict, or a
        winner that moved to a different click, releases the click it no longer holds so another
        install can claim it.
        """
        ...
