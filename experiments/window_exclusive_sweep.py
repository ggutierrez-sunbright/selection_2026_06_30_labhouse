"""window sweep under GREEDY STREAMING EXCLUSIVITY (one click credits at most one install).

same columns as the non-exclusive window_candidates_sweep, so the two are directly comparable.
installs are processed in event_ts order; each install takes its best still-unclaimed qualifying
click; a WEB winner consumes that click so no later install can reuse it. recency tiebreak off
(threshold + margin only), matching the document table. late-click re-attribution is naturally
supported: a late click is unclaimed until some install wins it.

per window we re-run the streaming pass (claims depend on the window). one O(clicks x installs)
precompute builds every qualifying (conf, ts, click_id, delta) per install; each window filters
by delta then streams with a fresh claimed-set.

usage: uv run python experiments/window_exclusive_sweep.py
"""

import collections
import csv
import statistics as st
from datetime import datetime

from attribution_engine.config import settings
from attribution_engine.matcher.apple_devices import canonical_model
from attribution_engine.matcher.fingerprint import parse_click, install_fingerprint
from attribution_engine.matcher.models import Platform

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
    return 1.0 if c.os_version and i.os_version and c.os_version == i.os_version else 0.7


def dev_score(c, i):
    cm, im = canonical_model(c.device_model), canonical_model(i.device_model)
    if cm and im and cm == im:
        return 1.0
    if c.device_brand and i.device_brand and c.device_brand == i.device_brand:
        return 0.5
    return 0.0


def load_clicks():
    by_plat = collections.defaultdict(list)
    with open(f"{DATA}/clicks.csv") as f:
        for r in csv.DictReader(f):
            fp = parse_click(r["click_id"], _ts(r["ts"]), r["ip"] or None, r["user_agent"] or None)
            if not fp.is_bot and fp.platform in (Platform.IOS, Platform.ANDROID):
                by_plat[fp.platform].append(fp)
    return by_plat


def precompute(by_plat):
    """per install: (install_event_ts, [ (conf, click_ts, click_id, delta_h) ]) for qualifying clicks."""
    max_w = max(WINDOWS_H) * 3600
    rows = []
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
                    if conf >= TH:
                        cand.append((conf, c.event_ts, c.id, d / 3600))
            rows.append((inst.event_ts, cand))
    # streaming order: installs settle in the order they arrive (by their own event_ts)
    rows.sort(key=lambda x: x[0])
    return rows


def sweep(rows, total_clicks):
    n = len(rows)
    out = []
    for w in WINDOWS_H:
        claimed = set()
        mix = collections.Counter()
        deltas, counts = [], []
        for _install_ts, cand in rows:
            avail = [e for e in cand if e[3] <= w and e[2] not in claimed]
            counts.append(len(avail))
            if not avail:
                mix["organic"] += 1
                continue
            avail.sort(key=lambda e: (-e[0], e[1], e[2]))
            best = avail[0]
            if len(avail) == 1 or (best[0] - avail[1][0]) >= MG:
                mix["web"] += 1
                deltas.append(best[3])
                claimed.add(best[2])  # consume the click
            else:
                mix["ambiguous"] += 1
        nz = [c for c in counts if c > 0]
        out.append({
            "w": w, "web": mix["web"], "amb": mix["ambiguous"], "org": mix["organic"],
            "med_winner": st.median(deltas) if deltas else 0,
            "conv": len(claimed) / total_clicks if total_clicks else 0,
            "med_cand": st.median(nz) if nz else 0,
            "disp": st.pstdev(nz) if len(nz) > 1 else 0,
        })
    return out, n


def main():
    by_plat = load_clicks()
    rows = precompute(by_plat)
    total_clicks = sum(len(v) for v in by_plat.values())
    out, n = sweep(rows, total_clicks)
    print(f"installs: {n}  eligible clicks: {total_clicks}")
    print(f"config: threshold={TH} margin={MG}  weights os/dev/ip={W_OS}/{W_DEV}/{W_IP}  "
          f"(GREEDY EXCLUSIVE, recency off)\n")
    print(f"{'window':>7}{'web':>13}{'ambiguous':>13}{'organic':>13}{'med winner':>12}"
          f"{'click conv':>12}{'med cand':>10}{'disp':>8}")
    for r in out:
        print(f"{r['w']:>6}h{r['web']:>7} {r['web']/n:>4.1%}{r['amb']:>7} {r['amb']/n:>4.1%}"
              f"{r['org']:>7} {r['org']/n:>4.1%}{r['med_winner']:>10.2f}h{r['conv']:>11.1%}"
              f"{r['med_cand']:>10.1f}{r['disp']:>8.1f}")
    print("\nGREEDY EXCLUSIVE: one click credits at most one install (first install in event_ts order wins it).")
    print("click conv = distinct winning clicks / eligible clicks; under exclusivity this equals web / eligible clicks.")


if __name__ == "__main__":
    main()
