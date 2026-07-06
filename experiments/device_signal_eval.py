"""measure the attribution lift from the device-model matching changes. NOT part of the app.

three device-scorer regimes, evaluated in ONE cross-compare pass (only the device sub-score
differs per pair, so os/ip/gates are computed once and three confidences derived):

    exact   - device match must be string-exact (the original scorer)
    samsung - + same-base-model credit for samsung region/carrier SKUs (sm-s938u ~ sm-s938u1)
    ios     - + apple hardware-id -> marketing-name mapping (iphone18,2 ~ iphone17promax)

prints the verdict split under each regime and how many installs change verdict between them.

usage: uv run python experiments/device_signal_eval.py [limit]
"""

import collections
import csv
import sys
import time
from datetime import datetime, timedelta

from attribution_engine.config import settings
from attribution_engine.matcher.apple_devices import canonical_model
from attribution_engine.matcher.fingerprint import Fingerprint, install_fingerprint, parse_click
from attribution_engine.matcher.models import Platform, Verdict

DATA = "data"
M = settings.matcher
W_OS, W_DEV, W_IP = M.weight_os_version, M.weight_device_model, M.weight_ip
WSUM = W_OS + W_DEV + W_IP
TH, MG = M.match_threshold, M.match_margin
WINDOW = timedelta(hours=M.attribution_window_hours)

import re

_SAMSUNG_BASE = re.compile(r"^(sm-[a-z]+\d+)")


def _base(model):
    if not model:
        return None
    m = _SAMSUNG_BASE.match(model)
    return m.group(1) if m else model


def _ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def os_score(click, install):
    if click.os_major is None or install.os_major is None or click.os_major != install.os_major:
        return 0.0
    if click.os_version and install.os_version and click.os_version == install.os_version:
        return 1.0
    return 0.7


def dev_scores(click, install):
    """(exact, samsung, ios) device sub-scores for one pair."""
    cm, im = click.device_model, install.device_model
    brand = 0.5 if click.device_brand and install.device_brand and click.device_brand == install.device_brand else 0.0
    # exact
    exact = 1.0 if cm and im and cm == im else brand
    # samsung base
    if cm and im and cm == im:
        samsung = 1.0
    elif cm and im and _base(cm) == _base(im):
        samsung = 0.9
    else:
        samsung = brand
    # ios map (apply canonical to both, then same tiers as samsung)
    ccm, cim = canonical_model(cm), canonical_model(im)
    if ccm and cim and ccm == cim:
        ios = 1.0
    elif ccm and cim and _base(ccm) == _base(cim):
        ios = 0.9
    else:
        ios = brand
    return exact, samsung, ios


def verdict(scored):
    """scored: list of (confidence, event_ts, click_id). replicate scoring.attribute."""
    q = [e for e in scored if e[0] >= TH]
    if not q:
        return Verdict.ORGANIC
    q.sort(key=lambda e: (-e[0], e[1], e[2]))
    if len(q) == 1 or (q[0][0] - q[1][0]) >= MG:
        return Verdict.WEB
    return Verdict.AMBIGUOUS


def main():
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 0

    clicks = []
    bots = 0
    with open(f"{DATA}/clicks.csv") as f:
        for r in csv.DictReader(f):
            fp = parse_click(r["click_id"], _ts(r["ts"]), r["ip"] or None, r["user_agent"] or None)
            bots += fp.is_bot
            clicks.append(fp)
    # bucket by platform (platform gate requires equal known platforms)
    by_plat = collections.defaultdict(list)
    for c in clicks:
        if not c.is_bot and c.platform in (Platform.IOS, Platform.ANDROID):
            by_plat[c.platform].append(c)
    print(f"clicks: {len(clicks)} (bots {bots}); ios {len(by_plat[Platform.IOS])} android {len(by_plat[Platform.ANDROID])}")

    counts = {k: collections.Counter() for k in ("exact", "samsung", "ios")}
    # per-install verdict triples, to count who moved
    moved_es = moved_si = 0
    lift_web = collections.Counter()
    t0 = time.monotonic()
    n = 0
    with open(f"{DATA}/installs.csv") as fin:
        for r in csv.DictReader(fin):
            n += 1
            inst = install_fingerprint(
                r["install_id"], _ts(r["ts"]), r["platform"] or None, r["os_version"] or None, r["device_model"] or None, r["ip"] or None
            )
            se, ss, si = [], [], []  # scored lists per regime
            if inst.platform in (Platform.IOS, Platform.ANDROID):
                for c in by_plat[inst.platform]:
                    if c.event_ts > inst.event_ts:  # future click gate
                        continue
                    if inst.event_ts - c.event_ts > WINDOW:  # time window gate
                        continue
                    o = os_score(c, inst)
                    ip = 1.0 if c.ip and inst.ip and c.ip == inst.ip else 0.0
                    de, ds, di = dev_scores(c, inst)
                    base = W_OS * o + W_IP * ip
                    ce = (base + W_DEV * de) / WSUM
                    cs = (base + W_DEV * ds) / WSUM
                    ci = (base + W_DEV * di) / WSUM
                    key = (c.event_ts, c.id)
                    se.append((ce, *key))
                    ss.append((cs, *key))
                    si.append((ci, *key))
            ve, vs, vi = verdict(se), verdict(ss), verdict(si)
            counts["exact"][ve.value] += 1
            counts["samsung"][vs.value] += 1
            counts["ios"][vi.value] += 1
            if ve != vs:
                moved_es += 1
            if vs != vi:
                moved_si += 1
            if ve != Verdict.WEB and vi == Verdict.WEB:
                lift_web[inst.platform] += 1
            if limit and n >= limit:
                break

    dt = time.monotonic() - t0
    print(f"installs: {n} in {dt:.1f}s\n")
    order = [Verdict.WEB.value, Verdict.AMBIGUOUS.value, Verdict.ORGANIC.value]
    print(f"{'regime':10}" + "".join(f"{v:>12}" for v in order))
    for regime in ("exact", "samsung", "ios"):
        c = counts[regime]
        print(f"{regime:10}" + "".join(f"{c[v]:>6} {c[v]/n:>4.1%}" for v in order))
    print()
    print(f"installs changed verdict exact->samsung: {moved_es} ({moved_es/n:.2%})")
    print(f"installs changed verdict samsung->ios:   {moved_si} ({moved_si/n:.2%})")
    print(f"newly-WEB (was not web -> web) exact->ios by platform: {dict(lift_web)}")
    we, wi = counts["exact"][Verdict.WEB.value], counts["ios"][Verdict.WEB.value]
    print(f"WEB attributions: exact {we} -> ios {wi}  (+{wi - we}, {(wi - we) / max(we,1):+.1%})")


if __name__ == "__main__":
    main()
