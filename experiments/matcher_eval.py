"""offline matcher evaluation over the sample CSVs. NOT part of the app.

feeds the real matcher (fingerprint + strategies + scoring) with data straight from
data/*.csv to get a grasp of how the current rules behave at scale. everything here is a
throwaway harness: an in-memory click list stands in for the DB candidate query, and the
verdicts are dumped to a CSV. nothing imports from this folder back into the package.

usage:
    uv run python experiments/matcher_eval.py [out.csv] [limit]
        out.csv  where to write per-install verdicts (default experiments/matcher_results.csv)
        limit    cap the number of installs (default 0 = all)

note: this cross-compares every click with every install (no coarse key), so the strategy
gates do all the narrowing. O(clicks x installs) - a couple of minutes for the full set.
"""

import collections
import csv
import sys
import time
from datetime import datetime, timedelta

from attribution_engine.config import settings
from attribution_engine.matcher.fingerprint import Fingerprint, install_fingerprint, parse_click
from attribution_engine.matcher.scoring import Attribution, attribute, build_gates, build_scorers

DATA = "data"


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def load_clicks() -> tuple[list[Fingerprint], int]:
    """parse every click into a fingerprint. bots stay in - the bot gate drops them."""
    clicks: list[Fingerprint] = []
    bots = 0
    with open(f"{DATA}/clicks.csv") as f:
        for r in csv.DictReader(f):
            fp = parse_click(r["click_id"], _ts(r["ts"]), r["ip"] or None, r["user_agent"] or None)
            bots += fp.is_bot
            clicks.append(fp)
    return clicks, bots


def write_row(w: "csv._writer", install_id: str, candidates: int, result: Attribution) -> None:
    confidence = ""
    if result.winning_click_id is not None:
        winner = next(e for e in result.edges if e.click_id == result.winning_click_id)
        confidence = f"{winner.confidence:.3f}"
    w.writerow([install_id, result.verdict.value, result.winning_click_id or "", confidence, candidates, len(result.edges)])


def main() -> None:
    out = sys.argv[1] if len(sys.argv) > 1 else "experiments/matcher_results.csv"
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else 0

    clicks, bots = load_clicks()
    print(f"clicks: {len(clicks)} (bots {bots})")

    gates = build_gates(settings.matcher)
    scorers = build_scorers(settings.matcher)
    th, mg = settings.matcher.match_threshold, settings.matcher.match_margin
    recency = timedelta(hours=settings.matcher.recency_tiebreak_hours)

    verdicts: collections.Counter[str] = collections.Counter()
    t0 = time.monotonic()
    n = 0
    with open(f"{DATA}/installs.csv") as fin, open(out, "w", newline="") as fout:
        w = csv.writer(fout)
        w.writerow(["install_id", "verdict", "winning_click_id", "confidence", "candidates", "edges"])
        for r in csv.DictReader(fin):
            n += 1
            inst = install_fingerprint(
                r["install_id"], _ts(r["ts"]), r["platform"] or None, r["os_version"] or None, r["device_model"] or None, r["ip"] or None
            )
            result = attribute(inst, clicks, gates, scorers, th, mg, recency_margin=recency)
            write_row(w, r["install_id"], len(clicks), result)
            verdicts[result.verdict.value] += 1
            if limit and n >= limit:
                break

    dt = time.monotonic() - t0
    print(f"installs: {n}  in {dt:.1f}s  ({n / dt:.0f}/s)")
    for v, c in verdicts.most_common():
        print(f"  {v:10} {c:6}  {c / n:.1%}")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
