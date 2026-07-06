"""sweep the qualify threshold, and measure a recency (last-touch) tiebreak counterfactual.
NOT part of the app. one cross-compare pass; results cached to experiments/out/.

- threshold sweep: vary the qualify threshold (margin/window fixed) and record the verdict
  split. the os-only score is 0.5 (exact os) / 0.35 (os major only), so thresholds either
  side of 0.5 show what "os alone must not qualify" buys.
- last-touch counterfactual: at the production threshold, for every AMBIGUOUS install, break
  the tie by most-recent click instead of declaring ambiguous. reports how many resolve and
  how close the recency gap is (a proxy for how safe that resolution is).

writes: experiments/out/threshold_sweep.csv
"""

import collections
import csv
import re
from datetime import datetime

from attribution_engine.config import settings
from attribution_engine.matcher.apple_devices import canonical_model
from attribution_engine.matcher.fingerprint import install_fingerprint, parse_click
from attribution_engine.matcher.models import Platform, Verdict

DATA, OUT = "data", "experiments/out"
M = settings.matcher
W_OS, W_DEV, W_IP = M.weight_os_version, M.weight_device_model, M.weight_ip
WSUM = W_OS + W_DEV + W_IP
MG, MAXW = M.match_margin, M.attribution_window_hours * 3600
THRESHOLDS = [0.35, 0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70]
SB = re.compile(r"^(sm-[a-z]+\d+)")


def base(m):
    x = SB.match(m) if m else None
    return x.group(1) if x else m


def _t(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def oss(c, i):
    if c.os_major is None or i.os_major is None or c.os_major != i.os_major:
        return 0.0
    return 1.0 if (c.os_version and i.os_version and c.os_version == i.os_version) else 0.7


def dvs(c, i):
    cm, im = canonical_model(c.device_model), canonical_model(i.device_model)
    if cm and im and cm == im:
        return 1.0
    if cm and im and base(cm) == base(im):
        return 0.9
    if c.device_brand and i.device_brand and c.device_brand == i.device_brand:
        return 0.5
    return 0.0


def verdict(cands, th):
    q = [e for e in cands if e[0] >= th]
    if not q:
        return Verdict.ORGANIC
    q.sort(key=lambda e: (-e[0], e[1], e[2]))
    if len(q) == 1 or (q[0][0] - q[1][0]) >= MG:
        return Verdict.WEB
    return Verdict.AMBIGUOUS


def main():
    clicks = []
    for r in csv.DictReader(open(f"{DATA}/clicks.csv")):
        fp = parse_click(r["click_id"], _t(r["ts"]), r["ip"] or None, r["user_agent"] or None)
        if not fp.is_bot and fp.platform in (Platform.IOS, Platform.ANDROID):
            clicks.append(fp)
    bp = collections.defaultdict(list)
    for c in clicks:
        bp[c.platform].append(c)

    counts = {th: collections.Counter() for th in THRESHOLDS}
    # last-touch counterfactual at production threshold
    TH0 = M.match_threshold
    amb0 = lt_resolved = lt_gap_big = 0
    lt_gaps = []
    for r in csv.DictReader(open(f"{DATA}/installs.csv")):
        inst = install_fingerprint(r["install_id"], _t(r["ts"]), r["platform"] or None,
                                   r["os_version"] or None, r["device_model"] or None, r["ip"] or None)
        cands = []  # (conf, event_ts, click_id, delta_h)
        if inst.platform in (Platform.IOS, Platform.ANDROID):
            for c in bp[inst.platform]:
                d = (inst.event_ts - c.event_ts).total_seconds()
                if d < 0 or d > MAXW:
                    continue
                conf = (W_OS * oss(c, inst) + W_IP * (1.0 if c.ip and inst.ip and c.ip == inst.ip else 0.0)
                        + W_DEV * dvs(c, inst)) / WSUM
                cands.append((conf, c.event_ts, c.id, d / 3600.0))
        for th in THRESHOLDS:
            counts[th][verdict(cands, th).value] += 1
        # counterfactual
        if verdict(cands, TH0) == Verdict.AMBIGUOUS:
            amb0 += 1
            tied = sorted([e for e in cands if e[0] >= TH0], key=lambda e: (-e[0], e[1], e[2]))
            top = tied[0][0]
            tset = [e for e in tied if (top - e[0]) < MG]
            tset.sort(key=lambda e: e[1], reverse=True)  # most recent first
            lt_resolved += 1  # last-touch always names one
            gap = (tset[0][1] - tset[1][1]).total_seconds() / 3600.0 if len(tset) > 1 else 999
            lt_gaps.append(gap)
            if gap >= 1.0:
                lt_gap_big += 1

    with open(f"{OUT}/threshold_sweep.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["threshold", "web", "web_pct", "ambiguous", "ambiguous_pct", "organic", "organic_pct"])
        tot = sum(counts[THRESHOLDS[0]].values())
        for th in THRESHOLDS:
            c = counts[th]
            w.writerow([th, c["web"], f"{c['web']/tot:.4f}", c["ambiguous"], f"{c['ambiguous']/tot:.4f}",
                        c["organic"], f"{c['organic']/tot:.4f}"])

    tot = sum(counts[THRESHOLDS[0]].values())
    print(f"installs {tot}   (margin {MG}, window {M.attribution_window_hours}h)\n")
    print(f"{'thresh':>7}{'web':>14}{'ambiguous':>14}{'organic':>14}")
    for th in THRESHOLDS:
        c = counts[th]
        mark = "  <- prod" if th == TH0 else ""
        print(f"{th:>7}" + "".join(f"{c[v]:>7} {c[v]/tot:>5.1%}" for v in ("web", "ambiguous", "organic")) + mark)

    import statistics as st
    print(f"\n=== last-touch tiebreak counterfactual (threshold {TH0}) ===")
    print(f"ambiguous installs: {amb0}")
    print(f"  recency gap between top-2 tied clicks: median {st.median(lt_gaps):.2f}h  mean {st.mean(lt_gaps):.2f}h")
    print(f"  tied top-2 separated by >=1h (safe to pick newest): {lt_gap_big} ({lt_gap_big/amb0:.1%})")
    print(f"  -> last-touch would convert all {amb0} ambiguous to web; {lt_gap_big} of them with a clear (>=1h) recency gap")
    print(f"\nwrote {OUT}/threshold_sweep.csv")


if __name__ == "__main__":
    main()
