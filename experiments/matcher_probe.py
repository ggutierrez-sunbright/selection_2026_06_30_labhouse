"""one-pass matcher probe: run the current scorer over the sample data ONCE, cache every
per-install result to CSV, and dump the derived distributions so we stop recomputing. NOT
part of the app.

writes to experiments/out/:
  per_install.csv    one row per install: verdict, candidate cardinality, confidences, the
                     winner delta, and (for ambiguous) the tied-set size + time spread.
  web_latency.csv    winning-click -> install delta (hours) for every WEB install.
  ambiguous.csv      one row per ambiguous install: tied count + tied-click time deltas.

usage: uv run python experiments/matcher_probe.py
"""

import collections
import csv
import os
import re
import statistics
from datetime import datetime

from attribution_engine.config import settings
from attribution_engine.matcher.apple_devices import canonical_model
from attribution_engine.matcher.fingerprint import install_fingerprint, parse_click
from attribution_engine.matcher.models import Platform, Verdict

DATA = "data"
OUT = "experiments/out"
M = settings.matcher
W_OS, W_DEV, W_IP = M.weight_os_version, M.weight_device_model, M.weight_ip
WSUM = W_OS + W_DEV + W_IP
TH, MG = M.match_threshold, M.match_margin
MAXW = M.attribution_window_hours * 3600
_SAMSUNG_BASE = re.compile(r"^(sm-[a-z]+\d+)")


def _base(m):
    x = _SAMSUNG_BASE.match(m) if m else None
    return x.group(1) if x else m


def _ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def os_score(c, i):
    if c.os_major is None or i.os_major is None or c.os_major != i.os_major:
        return 0.0
    return 1.0 if (c.os_version and i.os_version and c.os_version == i.os_version) else 0.7


def dev_score(c, i):
    cm, im = canonical_model(c.device_model), canonical_model(i.device_model)
    if cm and im and cm == im:
        return 1.0
    if cm and im and _base(cm) == _base(im):
        return 0.9
    if c.device_brand and i.device_brand and c.device_brand == i.device_brand:
        return 0.5
    return 0.0


def main():
    os.makedirs(OUT, exist_ok=True)
    clicks = []
    for r in csv.DictReader(open(f"{DATA}/clicks.csv")):
        fp = parse_click(r["click_id"], _ts(r["ts"]), r["ip"] or None, r["user_agent"] or None)
        if not fp.is_bot and fp.platform in (Platform.IOS, Platform.ANDROID):
            clicks.append(fp)
    by_plat = collections.defaultdict(list)
    for c in clicks:
        by_plat[c.platform].append(c)

    verdicts = collections.Counter()
    card_amb = []  # qualifying-candidate count per ambiguous install
    tied_amb = []  # tied-set size per ambiguous install
    span_amb = []  # time spread (h) across the tied clicks per ambiguous install
    web_lat = []

    fpi = open(f"{OUT}/per_install.csv", "w", newline="")
    fam = open(f"{OUT}/ambiguous.csv", "w", newline="")
    wpi = csv.writer(fpi)
    wam = csv.writer(fam)
    wpi.writerow(["install_id", "platform", "verdict", "n_qualifying", "best_conf", "second_conf",
                  "margin", "winner_click_id", "winner_delta_h", "tied_n", "tied_span_h",
                  "tied_min_delta_h", "tied_max_delta_h"])
    wam.writerow(["install_id", "platform", "n_qualifying", "tied_n", "tied_span_h",
                  "tied_min_delta_h", "tied_max_delta_h", "tied_deltas_h"])

    for r in csv.DictReader(open(f"{DATA}/installs.csv")):
        inst = install_fingerprint(r["install_id"], _ts(r["ts"]), r["platform"] or None,
                                   r["os_version"] or None, r["device_model"] or None, r["ip"] or None)
        cand = []  # (conf, event_ts, click_id, delta_h)
        if inst.platform in (Platform.IOS, Platform.ANDROID):
            for c in by_plat[inst.platform]:
                d = (inst.event_ts - c.event_ts).total_seconds()
                if d < 0 or d > MAXW:
                    continue
                conf = (W_OS * os_score(c, inst) + W_IP * (1.0 if c.ip and inst.ip and c.ip == inst.ip else 0.0)
                        + W_DEV * dev_score(c, inst)) / WSUM
                if conf >= TH:
                    cand.append((conf, c.event_ts, c.id, d / 3600.0))
        cand.sort(key=lambda e: (-e[0], e[1], e[2]))
        n = len(cand)
        best = cand[0][0] if n else ""
        second = cand[1][0] if n > 1 else ""
        margin = (cand[0][0] - cand[1][0]) if n > 1 else ""

        if n == 0:
            verdict = Verdict.ORGANIC
        elif n == 1 or (cand[0][0] - cand[1][0]) >= MG:
            verdict = Verdict.WEB
        else:
            verdict = Verdict.AMBIGUOUS
        verdicts[verdict.value] += 1

        winner_id = winner_delta = tied_n = tied_span = tied_min = tied_max = ""
        if verdict == Verdict.WEB:
            winner_id, winner_delta = cand[0][2], cand[0][3]
            tied_n = 1
            web_lat.append(cand[0][3])
        elif verdict == Verdict.AMBIGUOUS:
            tied = [e for e in cand if (cand[0][0] - e[0]) < MG]  # the indistinguishable set
            deltas = [e[3] for e in tied]
            tied_n = len(tied)
            tied_min, tied_max = min(deltas), max(deltas)
            tied_span = tied_max - tied_min  # time spread across the tied clicks
            card_amb.append(n)
            tied_amb.append(tied_n)
            span_amb.append(tied_span)
            wam.writerow([r["install_id"], inst.platform, n, tied_n, f"{tied_span:.3f}",
                          f"{tied_min:.3f}", f"{tied_max:.3f}", "|".join(f"{x:.3f}" for x in sorted(deltas))])

        wpi.writerow([r["install_id"], inst.platform, verdict.value, n,
                      f"{best:.4f}" if best != "" else "", f"{second:.4f}" if second != "" else "",
                      f"{margin:.4f}" if margin != "" else "", winner_id,
                      f"{winner_delta:.3f}" if winner_delta != "" else "", tied_n,
                      f"{tied_span:.3f}" if tied_span != "" else "",
                      f"{tied_min:.3f}" if tied_min != "" else "", f"{tied_max:.3f}" if tied_max != "" else ""])
    fpi.close()
    fam.close()

    with open(f"{OUT}/web_latency.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["winner_delta_h"])
        for x in web_lat:
            w.writerow([f"{x:.4f}"])

    def pct(v, p):
        return statistics.quantiles(v, n=100)[p - 1] if len(v) > 1 else v[0]

    tot = sum(verdicts.values())
    print(f"installs {tot}: " + "  ".join(f"{k} {c} ({c/tot:.1%})" for k, c in verdicts.most_common()))
    print(f"\nambiguous installs: {len(card_amb)}")
    print("  qualifying-candidate cardinality: "
          f"min {min(card_amb)}  median {int(statistics.median(card_amb))}  "
          f"mean {statistics.mean(card_amb):.1f}  p90 {int(pct(card_amb,90))}  max {max(card_amb)}")
    print("  tied-set size (within margin):    "
          f"min {min(tied_amb)}  median {int(statistics.median(tied_amb))}  "
          f"mean {statistics.mean(tied_amb):.1f}  p90 {int(pct(tied_amb,90))}  max {max(tied_amb)}")
    print("  tied-click time spread (hours):   "
          f"median {statistics.median(span_amb):.2f}  mean {statistics.mean(span_amb):.2f}  "
          f"p90 {pct(span_amb,90):.2f}  max {max(span_amb):.2f}")
    within1h = sum(s <= 1 for s in span_amb)
    print(f"  tied clicks within 1h of each other: {within1h} ({within1h/len(span_amb):.1%})  "
          f"-> clustered (likely same session) vs spread-out coincidences")
    print(f"\ncardinality histogram (qualifying candidates, ambiguous only):")
    hc = collections.Counter(min(c, 20) for c in card_amb)
    for k in sorted(hc):
        lab = f"{k}+" if k == 20 else str(k)
        print(f"  {lab:>3}: {hc[k]:>6} {'#'*int(60*hc[k]/max(hc.values()))}")
    print(f"\nwrote {OUT}/per_install.csv, {OUT}/ambiguous.csv, {OUT}/web_latency.csv")


if __name__ == "__main__":
    main()
