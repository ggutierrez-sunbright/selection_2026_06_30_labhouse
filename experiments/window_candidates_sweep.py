"""recency-OFF sweep over tight windows: qualifying-candidate distribution + WEB winner median.

reuses the same precompute + scoring as window_precision_sweep, but reports, per window:
  - the distribution of QUALIFYING candidates per install (conf >= threshold, within window)
  - the verdict mix
  - the median WEB winner->install delta

usage: uv run python experiments/window_candidates_sweep.py
"""

import collections
import csv
import statistics as st
import time
from datetime import datetime

from attribution_engine.config import settings
from attribution_engine.matcher.apple_devices import canonical_model
from attribution_engine.matcher.fingerprint import parse_click, install_fingerprint
from attribution_engine.matcher.models import Platform, Verdict

DATA = "data"
M = settings.matcher
W_OS, W_DEV, W_IP = M.weight_os_version, M.weight_device_model, M.weight_ip
WSUM = W_OS + W_DEV + W_IP
TH, MG = M.match_threshold, M.match_margin
WINDOWS_H = [12, 8, 4, 3, 2, 1, 0.5]


def _ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def os_score(c, i):
    if c.os_major is None or i.os_major is None or c.os_major != i.os_major:
        return 0.0
    if c.os_version and i.os_version and c.os_version == i.os_version:
        return 1.0
    return 0.7


def dev_score(c, i):
    cm, im = canonical_model(c.device_model), canonical_model(i.device_model)
    if cm and im and cm == im:
        return 1.0
    if c.device_brand and i.device_brand and c.device_brand == i.device_brand:
        return 0.5
    return 0.0


def verdict_and_winner(cand):
    """recency-OFF verdict (threshold + margin only), returning (verdict, winner_click_id, delta_h)."""
    scored = [e for e in cand if e[0] >= TH]
    if not scored:
        return Verdict.ORGANIC, None, None
    scored.sort(key=lambda e: (-e[0], e[1], e[2]))
    best = scored[0]
    if len(scored) == 1 or (best[0] - scored[1][0]) >= MG:
        return Verdict.WEB, best[2], best[3]
    return Verdict.AMBIGUOUS, None, None


def pctile(xs, p):
    if not xs:
        return 0
    s = sorted(xs)
    return s[min(len(s) - 1, int(p * len(s)))]


def load_clicks():
    by_plat = collections.defaultdict(list)
    with open(f"{DATA}/clicks.csv") as f:
        for r in csv.DictReader(f):
            fp = parse_click(r["click_id"], _ts(r["ts"]), r["ip"] or None, r["user_agent"] or None)
            if not fp.is_bot and fp.platform in (Platform.IOS, Platform.ANDROID):
                by_plat[fp.platform].append(fp)
    return by_plat


def precompute(by_plat):
    max_w = max(WINDOWS_H) * 3600
    per_install = []
    with open(f"{DATA}/installs.csv") as fin:
        for r in csv.DictReader(fin):
            inst = install_fingerprint(
                r["install_id"], _ts(r["ts"]), r["platform"] or None,
                r["os_version"] or None, r["device_model"] or None, r["ip"] or None,
            )
            cand = []
            if inst.platform in (Platform.IOS, Platform.ANDROID):
                for c in by_plat[inst.platform]:
                    d = (inst.event_ts - c.event_ts).total_seconds()
                    if d < 0 or d > max_w:
                        continue
                    o = os_score(c, inst)
                    ip = 1.0 if c.ip and inst.ip and c.ip == inst.ip else 0.0
                    conf = (W_OS * o + W_IP * ip + W_DEV * dev_score(c, inst)) / WSUM
                    cand.append((conf, c.event_ts, c.id, d / 3600.0))
            per_install.append(cand)
    return per_install


def main():
    t0 = time.monotonic()
    by_plat = load_clicks()
    per_install = precompute(by_plat)
    n = len(per_install)
    total_clicks = sum(len(v) for v in by_plat.values())  # eligible clicks (non-bot, ios/android)
    print(f"installs: {n}  eligible clicks: {total_clicks}  precompute: {time.monotonic()-t0:.1f}s")
    print(f"config: threshold={TH} margin={MG}  weights os/dev/ip={W_OS}/{W_DEV}/{W_IP}  (recency OFF)\n")

    print("qualifying candidates per install (conf >= threshold, within window)")
    print(f"{'window':>7}{'mean':>7}{'median':>8}{'p90':>6}{'p95':>6}{'p99':>6}{'max':>6}"
          f"{'  0cand':>9}{'1cand':>8}{'2+cand':>8}")
    mixes, meds, convs, medcand, disp = {}, {}, {}, {}, {}
    for w in WINDOWS_H:
        counts, deltas = [], []
        winners = set()
        mix = collections.Counter()
        for cand in per_install:
            q = [e for e in cand if e[3] <= w and e[0] >= TH]
            counts.append(len(q))
            v, wc, wd = verdict_and_winner([e for e in cand if e[3] <= w])
            mix[v.value] += 1
            if v == Verdict.WEB and wd is not None:
                deltas.append(wd)
                winners.add(wc)
        mixes[w], meds[w] = mix, (st.median(deltas) if deltas else 0)
        convs[w] = len(winners) / total_clicks if total_clicks else 0
        # candidate cardinality among installs that have at least one candidate (0-cand installs
        # would swamp the median at 0 and hide the tied-pile size that drives ambiguity)
        nonzero = [c for c in counts if c > 0]
        medcand[w] = st.median(nonzero) if nonzero else 0
        disp[w] = st.pstdev(nonzero) if len(nonzero) > 1 else 0
        c0 = sum(1 for x in counts if x == 0)
        c1 = sum(1 for x in counts if x == 1)
        c2 = sum(1 for x in counts if x >= 2)
        mean = sum(counts) / len(counts)
        print(f"{w:>6}h{mean:>7.2f}{st.median(counts):>8.0f}{pctile(counts,.9):>6}{pctile(counts,.95):>6}"
              f"{pctile(counts,.99):>6}{max(counts):>6}"
              f"{c0:>7} {c0/n:>4.0%}{c1:>7} {c1/n:>4.0%}{c2:>7} {c2/n:>4.0%}")

    print("\nverdict mix + WEB winner median + click conversion rate + candidate cardinality")
    print(f"{'window':>7}{'web':>13}{'amb':>13}{'organic':>13}{'med winner':>12}{'click conv':>12}"
          f"{'med cand':>10}{'disp':>8}{'cand/h':>9}{'disp/h':>9}")
    for w in WINDOWS_H:
        m = mixes[w]
        print(f"{w:>6}h{m['web']:>7} {m['web']/n:>4.1%}{m['ambiguous']:>7} {m['ambiguous']/n:>4.1%}"
              f"{m['organic']:>7} {m['organic']/n:>4.1%}{meds[w]:>10.2f}h{convs[w]:>11.1%}"
              f"{medcand[w]:>10.1f}{disp[w]:>8.1f}{medcand[w]/w:>9.2f}{disp[w]/w:>9.2f}")
    print("\nclick conv = distinct winning clicks / eligible clicks (a click may win >1 install; counted once)")
    print("med cand / disp = median and stdev of qualifying-candidate count, over installs with >=1 candidate")
    print("cand/h, disp/h = med cand and disp normalized by window width (candidate accrual density)")


if __name__ == "__main__":
    main()
