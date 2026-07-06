"""sweep the attribution window for the current (ios-map) scorer. NOT part of the app.

one cross-compare pass: per install, collect every qualifying click with its (confidence,
time-delta), then derive the verdict at each candidate window by filtering on the delta.

usage: uv run python experiments/window_sweep.py
"""

import collections
import csv
import re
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
WINDOWS_H = [72, 48, 24, 12, 8, 6, 3, 1]
_SAMSUNG_BASE = re.compile(r"^(sm-[a-z]+\d+)")


def _base(m):
    if not m:
        return None
    x = _SAMSUNG_BASE.match(m)
    return x.group(1) if x else m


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
    if cm and im and _base(cm) == _base(im):
        return 0.9
    if c.device_brand and i.device_brand and c.device_brand == i.device_brand:
        return 0.5
    return 0.0


def verdict(scored):
    q = [e for e in scored if e[0] >= TH]
    if not q:
        return Verdict.ORGANIC
    q.sort(key=lambda e: (-e[0], e[1], e[2]))
    if len(q) == 1 or (q[0][0] - q[1][0]) >= MG:
        return Verdict.WEB
    return Verdict.AMBIGUOUS


def main():
    clicks = []
    with open(f"{DATA}/clicks.csv") as f:
        for r in csv.DictReader(f):
            fp = parse_click(r["click_id"], _ts(r["ts"]), r["ip"] or None, r["user_agent"] or None)
            if not fp.is_bot and fp.platform in (Platform.IOS, Platform.ANDROID):
                clicks.append(fp)
    by_plat = collections.defaultdict(list)
    for c in clicks:
        by_plat[c.platform].append(c)

    max_w = max(WINDOWS_H) * 3600
    counts = {w: collections.Counter() for w in WINDOWS_H}
    t0 = time.monotonic()
    n = 0
    with open(f"{DATA}/installs.csv") as fin:
        for r in csv.DictReader(fin):
            n += 1
            inst = install_fingerprint(
                r["install_id"], _ts(r["ts"]), r["platform"] or None, r["os_version"] or None, r["device_model"] or None, r["ip"] or None
            )
            cand = []  # (confidence, event_ts, click_id, delta_seconds)
            if inst.platform in (Platform.IOS, Platform.ANDROID):
                for c in by_plat[inst.platform]:
                    d = (inst.event_ts - c.event_ts).total_seconds()
                    if d < 0 or d > max_w:
                        continue
                    o = os_score(c, inst)
                    ip = 1.0 if c.ip and inst.ip and c.ip == inst.ip else 0.0
                    conf = (W_OS * o + W_IP * ip + W_DEV * dev_score(c, inst)) / WSUM
                    cand.append((conf, c.event_ts, c.id, d))
            for w in WINDOWS_H:
                lim = w * 3600
                counts[w][verdict([(cf, ts, cid) for cf, ts, cid, d in cand if d <= lim]).value] += 1

    dt = time.monotonic() - t0
    print(f"installs: {n} in {dt:.1f}s\n")
    print(f"{'window':>8}" + "".join(f"{v:>14}" for v in ("web", "ambiguous", "organic")))
    for w in WINDOWS_H:
        c = counts[w]
        print(f"{w:>6}h " + "".join(f"{c[v]:>7} {c[v]/n:>5.1%}" for v in ("web", "ambiguous", "organic")))


if __name__ == "__main__":
    main()
