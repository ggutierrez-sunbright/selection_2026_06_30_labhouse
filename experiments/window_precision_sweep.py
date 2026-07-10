"""sweep the attribution window on TWO axes at once: volume (verdict mix) and precision
(how close the WEB winner sits to the install). NOT part of the app.

the question this answers: the 72h window calls installs WEB on a single os/device-matching
click that can sit a full day before the install. against the bimodal latency (causal is a
sub-1h spike, the rest a uniform coincidental floor), those far-delta WEBs are probably
coincidental. does shrinking the window raise WEB volume AND concentrate it on causal-latency
matches - and does the recency tiebreak change the picture?

one O(clicks x installs) pass builds, per install, every qualifying (confidence, delta) pair
using the SAME scorers the live matcher uses. then per window we filter by delta and derive the
verdict with the real threshold+margin+recency logic (copied from scoring.attribute), recording
the WEB winner's delta so we can report precision, not just counts.

usage: uv run python experiments/window_precision_sweep.py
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
RECENCY_H = M.recency_tiebreak_hours
WINDOWS_H = [72, 48, 24, 12, 8, 6, 3, 1]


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


def verdict_and_winner(cand, recency_h):
    """faithful copy of scoring.attribute's verdict logic, returning (verdict, winner_delta_h).

    cand: list of (confidence, event_ts, click_id, delta_h). recency_h None disables the tiebreak.
    """
    scored = [e for e in cand if e[0] >= TH]
    if not scored:
        return Verdict.ORGANIC, None
    scored.sort(key=lambda e: (-e[0], e[1], e[2]))
    best = scored[0]
    if len(scored) == 1 or (best[0] - scored[1][0]) >= MG:
        return Verdict.WEB, best[3]
    if recency_h is not None:
        tied = sorted((e for e in scored if (best[0] - e[0]) < MG), key=lambda e: e[1], reverse=True)
        if len(tied) == 1 or (tied[0][1] - tied[1][1]).total_seconds() >= recency_h * 3600:
            return Verdict.WEB, tied[0][3]
    return Verdict.AMBIGUOUS, None


def load_clicks():
    by_plat = collections.defaultdict(list)
    with open(f"{DATA}/clicks.csv") as f:
        for r in csv.DictReader(f):
            fp = parse_click(r["click_id"], _ts(r["ts"]), r["ip"] or None, r["user_agent"] or None)
            if not fp.is_bot and fp.platform in (Platform.IOS, Platform.ANDROID):
                by_plat[fp.platform].append(fp)
    return by_plat


def precompute(by_plat):
    """per install: every qualifying (conf, ts, click_id, delta_h) within the widest window."""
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


def report(per_install, recency_h, label):
    n = len(per_install)
    print(f"\n=== recency: {label} ===")
    hdr = f"{'window':>7}{'web':>13}{'amb':>13}{'organic':>13}" \
          f"{'web<1h':>9}{'web>8h':>9}{'med dh':>9}"
    print(hdr)
    for w in WINDOWS_H:
        lim = w
        mix = collections.Counter()
        deltas = []
        for cand in per_install:
            sub = [e for e in cand if e[3] <= lim]
            v, wd = verdict_and_winner(sub, recency_h)
            mix[v.value] += 1
            if v == Verdict.WEB and wd is not None:
                deltas.append(wd)
        web = mix["web"]
        under1 = sum(1 for d in deltas if d < 1) / web if web else 0
        over8 = sum(1 for d in deltas if d > 8) / web if web else 0
        med = st.median(deltas) if deltas else 0
        print(f"{w:>6}h{web:>7} {web/n:>4.1%}{mix['ambiguous']:>7} {mix['ambiguous']/n:>4.1%}"
              f"{mix['organic']:>7} {mix['organic']/n:>4.1%}{under1:>8.1%}{over8:>8.1%}{med:>8.1f}h")


def main():
    t0 = time.monotonic()
    by_plat = load_clicks()
    per_install = precompute(by_plat)
    print(f"installs: {len(per_install)}  precompute: {time.monotonic()-t0:.1f}s")
    print(f"config: threshold={TH} margin={MG} recency={RECENCY_H}h  weights os/dev/ip={W_OS}/{W_DEV}/{W_IP}")
    report(per_install, RECENCY_H, f"ON ({RECENCY_H}h)")
    report(per_install, None, "OFF (margin only)")
    print("\nweb<1h = share of WEB whose winning click is within 1h of the install (causal-latency)")
    print("web>8h = share of WEB whose winner sits >8h out (likely coincidental)")
    print("med dh = median winner->install delta among WEB")


if __name__ == "__main__":
    main()
