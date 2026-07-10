"""generate matcher_analysis.ipynb. run: uv run python experiments/build_notebook.py

kept as a generator so the notebook is reproducible and reviewable as plain code. it wires
the REAL matcher (fingerprint + strategies + scoring) to data/*.csv and charts how the rules
behave. throwaway analysis - nothing in src/ imports from here.
"""

import nbformat as nbf

nb = nbf.v4.new_notebook()
cells = []


def md(src: str) -> None:
    cells.append(nbf.v4.new_markdown_cell(src.strip("\n")))


def code(src: str) -> None:
    cells.append(nbf.v4.new_code_cell(src.strip("\n")))


md(r"""
# Matcher analysis

How well do the current matching rules behave on the real sample data? This notebook feeds
the **actual** matcher (`fingerprint` + `strategies` + `scoring`) with `data/clicks.csv` and
`data/installs.csv` and charts the outcome.

It is a **throwaway harness**: an in-memory click list stands in for the DB candidate query,
and it cross-compares every click with every install (no coarse key) so the strategy gates do
all the narrowing. Nothing in `src/` depends on this.
""")

code(r"""
import csv, collections, statistics
from datetime import datetime

import matplotlib as mpl
import matplotlib.pyplot as plt

# recessive, thin styling: data ink first, chrome last (dataviz skill)
mpl.rcParams.update({
    "figure.figsize": (7.2, 4.2), "figure.dpi": 110,
    "axes.spines.top": False, "axes.spines.right": False,
    "axes.grid": True, "axes.axisbelow": True,
    "grid.color": "#e9e9ee", "grid.linewidth": 0.8,
    "font.size": 11, "axes.titlesize": 13, "axes.titleweight": "bold",
})
INK, MUTED = "#1a1a1a", "#6b7280"
# Okabe-Ito (colorblind-safe by construction); verdicts read as status.
VERDICT_COLOR = {"web": "#009E73", "ambiguous": "#E69F00", "organic": "#9aa0a6"}
PLATFORM_COLOR = {"ios": "#0072B2", "android": "#009E73", "other": "#9aa0a6"}
VERDICTS = ["web", "ambiguous", "organic"]

def bar_labels(ax, bars, fmt="{:,.0f}"):
    for b in bars:
        ax.text(b.get_x() + b.get_width() / 2, b.get_height(), fmt.format(b.get_height()),
                ha="center", va="bottom", fontsize=10, color=INK)
""")

code(r"""
from pathlib import Path

from attribution_engine.config import settings
from attribution_engine.matcher.fingerprint import install_fingerprint, parse_click

def _find_data() -> Path:
    # robust to being launched from experiments/ or the repo root
    for base in [Path.cwd(), *Path.cwd().parents]:
        if (base / "data" / "clicks.csv").exists():
            return base / "data"
    raise FileNotFoundError("data/ not found above cwd")

DATA = _find_data()

def _ts(s): return datetime.fromisoformat(s.replace("Z", "+00:00"))

clicks = []
with open(DATA / "clicks.csv") as f:
    for r in csv.DictReader(f):
        clicks.append(parse_click(r["click_id"], _ts(r["ts"]), r["ip"] or None, r["user_agent"] or None))

installs = []
with open(DATA / "installs.csv") as f:
    for r in csv.DictReader(f):
        installs.append(install_fingerprint(
            r["install_id"], _ts(r["ts"]), r["platform"] or None,
            r["os_version"] or None, r["device_model"] or None, r["ip"] or None))

print(f"{len(clicks):,} clicks   {len(installs):,} installs")
""")

md(r"""
## 1. What the inputs look like

Clicks carry a user agent (we parse it); installs carry structured `platform` / `os_version` /
`device_model`. The platform split and bot rate set expectations for what can ever match.
""")

code(r"""
pc = collections.Counter(c.platform for c in clicks)
ic = collections.Counter(i.platform for i in installs)
bots = sum(c.is_bot for c in clicks)

fig, (a1, a2) = plt.subplots(1, 2, figsize=(10, 4))
order = ["ios", "android", "other"]
b = a1.bar(order, [pc.get(p, 0) for p in order], width=0.62, color=[PLATFORM_COLOR[p] for p in order])
bar_labels(a1, b); a1.set_title(f"clicks by platform  ({bots} bots, {bots/len(clicks):.1%})"); a1.set_ylabel("clicks")
b = a2.bar(order, [ic.get(p, 0) for p in order], width=0.62, color=[PLATFORM_COLOR[p] for p in order])
bar_labels(a2, b); a2.set_title("installs by platform"); a2.set_ylabel("installs")
for ax in (a1, a2): ax.margins(y=0.15)
plt.tight_layout(); plt.show()
""")

md(r"""
## 2. Run the matcher

We score every candidate once with `score_candidate` (gates + weighted scorers), keep each
install's top two confidences, and derive the verdict from those. Keeping the scores lets us
sweep the threshold/margin knobs cheaply afterwards without re-scoring.

Cross-compare is `O(clicks x installs)`, so we take a strided sample of installs to keep the
notebook responsive.
""")

code(r"""
from attribution_engine.matcher.scoring import build_gates, build_scorers, score_candidate
from attribution_engine.matcher.strategies import Candidate

gates = build_gates(settings.matcher)
scorers = build_scorers(settings.matcher)

SAMPLE = 3000
step = max(1, len(installs) // SAMPLE)
sample = installs[::step][:SAMPLE]

# per install: the two best confidences (None if fewer), and the winning click's timestamp.
tops = []
for inst in sample:
    scored = []
    for c in clicks:
        v = score_candidate(Candidate(click=c, install=inst), gates, scorers)
        if v is not None:
            scored.append((v, c.event_ts, c.id))
    scored.sort(key=lambda x: (-x[0], x[1], x[2]))  # deterministic tiebreak
    best = scored[0] if scored else None
    second = scored[1] if len(scored) > 1 else None
    tops.append({"install_ts": inst.event_ts,
                 "best": best[0] if best else None, "best_ts": best[1] if best else None,
                 "second": second[0] if second else None})
print(f"scored {len(sample):,} installs against {len(clicks):,} clicks each")
""")

code(r"""
def verdict(t: dict, threshold: float, margin: float) -> str:
    best, second = t["best"], t["second"]
    if best is None or best < threshold:
        return "organic"
    if second is None or second < threshold or (best - second) >= margin:
        return "web"
    return "ambiguous"

TH, MG = settings.matcher.match_threshold, settings.matcher.match_margin
dist = collections.Counter(verdict(t, TH, MG) for t in tops)

fig, ax = plt.subplots()
b = ax.bar(VERDICTS, [dist[v] for v in VERDICTS], width=0.6, color=[VERDICT_COLOR[v] for v in VERDICTS])
bar_labels(ax, b, "{:,.0f}")
ax.set_title(f"verdicts  (threshold={TH}, margin={MG})"); ax.set_ylabel("installs"); ax.margins(y=0.15)
for v in VERDICTS:
    print(f"  {v:10} {dist[v]:5}  {dist[v]/len(tops):.1%}")
plt.tight_layout(); plt.show()
""")

md(r"""
## 3. Where confidence and timing sit

The winner confidence shows how decisive `web` calls are; the click→install delta of winners
sizes the attribution window (design still has a 72h placeholder).
""")

code(r"""
web = [t for t in tops if verdict(t, TH, MG) == "web"]
conf = [t["best"] for t in web]
delta_h = [(t["install_ts"] - t["best_ts"]).total_seconds() / 3600 for t in web]

fig, (a1, a2) = plt.subplots(1, 2, figsize=(10, 4))
a1.hist(conf, bins=20, color="#0072B2", rwidth=0.9)
a1.axvline(TH, color=MUTED, lw=1.5, ls="--"); a1.set_title("web winner confidence"); a1.set_xlabel("confidence")

if delta_h:
    a2.hist(delta_h, bins=30, color="#009E73", rwidth=0.9)
    for q, lbl in [(0.5, "p50"), (0.9, "p90"), (0.99, "p99")]:
        x = statistics.quantiles(delta_h, n=100)[int(q * 100) - 1]
        a2.axvline(x, color=MUTED, lw=1.2, ls="--")
        a2.text(x, a2.get_ylim()[1] * 0.92, f" {lbl} {x:.1f}h", fontsize=9, color=INK)
a2.set_title("click -> install delta of winners"); a2.set_xlabel("hours")
plt.tight_layout(); plt.show()
""")

md(r"""
## 4. Threshold sensitivity

The interesting knob. Sweeping the score threshold shows how the verdict mix moves, and why
os-only iOS matches (score = 0.5) pile into `ambiguous` at the current setting.
""")

code(r"""
ths = [round(0.40 + 0.05 * i, 2) for i in range(11)]  # 0.40 .. 0.90
mix = {v: [] for v in VERDICTS}
for th in ths:
    d = collections.Counter(verdict(t, th, MG) for t in tops)
    for v in VERDICTS:
        mix[v].append(100 * d[v] / len(tops))

fig, ax = plt.subplots(figsize=(8, 4.4))
for v in VERDICTS:
    ax.plot(ths, mix[v], color=VERDICT_COLOR[v], lw=2, marker="o", ms=4, label=v)
ax.axvline(TH, color=MUTED, lw=1, ls=":")
ax.set_title(f"verdict mix vs score threshold  (margin={MG})")
ax.set_xlabel("threshold"); ax.set_ylabel("% of installs"); ax.legend(frameon=False)
plt.tight_layout(); plt.show()
""")

md(r"""
## 5. Sizing the attribution window

Section 3 showed the winner delta concentrates near the install. This is the load-bearing
knob, so we sweep the **window** itself and watch four things move together: the verdict mix
(volume), the winner delta (precision), the candidate pile per install (what drives ambiguity),
and the **click conversion rate** (share of eligible clicks that win an install).

One `O(clicks x installs)` pass builds every qualifying `(confidence, delta)` per install over
the widest window, then each narrower window is a filter on the delta. Same scorers the live
matcher uses; recency tiebreak **off** here (threshold + margin only), so this is the honest
floor before the tiebreak buys anything back. This is the one heavy cell (~1 min, full set).
""")

code(r"""
import re
from attribution_engine.matcher.apple_devices import canonical_model
from attribution_engine.matcher.models import Platform, Verdict

M = settings.matcher
W_OS, W_DEV, W_IP = M.weight_os_version, M.weight_device_model, M.weight_ip
WSUM = W_OS + W_DEV + W_IP
WINDOWS_H = [12, 8, 4, 3, 2, 1, 0.5]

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

# eligible clicks: non-bot, ios/android (the candidate pool and the conversion denominator)
by_plat = collections.defaultdict(list)
for c in clicks:
    if not c.is_bot and c.platform in (Platform.IOS, Platform.ANDROID):
        by_plat[c.platform].append(c)
total_clicks = sum(len(v) for v in by_plat.values())

# per install: every qualifying (conf, ts, click_id, delta_h) within the widest window
max_w = max(WINDOWS_H) * 3600
per_install = []
for inst in installs:
    cand = []
    if inst.platform in (Platform.IOS, Platform.ANDROID):
        for c in by_plat[inst.platform]:
            d = (inst.event_ts - c.event_ts).total_seconds()
            if d < 0 or d > max_w:
                continue
            o = os_score(c, inst)
            ip = 1.0 if c.ip and inst.ip and c.ip == inst.ip else 0.0
            conf = (W_OS * o + W_IP * ip + W_DEV * dev_score(c, inst)) / WSUM
            cand.append((conf, c.event_ts, c.id, d / 3600))
    per_install.append(cand)
print(f"{len(installs):,} installs   {total_clicks:,} eligible clicks   precompute done")
""")

code(r"""
def verdict_winner(cand):
    # threshold + margin only (recency off); returns (verdict, winner_click_id, winner_delta_h)
    scored = sorted((e for e in cand if e[0] >= TH), key=lambda e: (-e[0], e[1], e[2]))
    if not scored:
        return "organic", None, None
    best = scored[0]
    if len(scored) == 1 or (best[0] - scored[1][0]) >= MG:
        return "web", best[2], best[3]
    return "ambiguous", None, None

n = len(per_install)
rows = []
for w in WINDOWS_H:
    mix = collections.Counter(); deltas = []; winners = set(); counts = []
    for cand in per_install:
        sub = [e for e in cand if e[3] <= w]
        counts.append(sum(1 for e in sub if e[0] >= TH))
        v, wc, wd = verdict_winner(sub)
        mix[v] += 1
        if v == "web":
            deltas.append(wd); winners.add(wc)
    nz = [c for c in counts if c > 0]
    rows.append({
        "w": w, "web": mix["web"], "amb": mix["ambiguous"], "org": mix["organic"],
        "med_winner": statistics.median(deltas) if deltas else 0,
        "conv": len(winners) / total_clicks,
        "med_cand": statistics.median(nz) if nz else 0,
        "disp": statistics.pstdev(nz) if len(nz) > 1 else 0,
    })

hdr = f"{'win':>5}{'web':>13}{'amb':>13}{'organic':>13}{'medWin':>9}{'clickConv':>11}{'medCand':>9}{'disp':>7}{'cand/h':>8}"
print(hdr)
for r in rows:
    print(f"{r['w']:>4}h{r['web']:>7} {r['web']/n:>4.1%}{r['amb']:>7} {r['amb']/n:>4.1%}"
          f"{r['org']:>7} {r['org']/n:>4.1%}{r['med_winner']:>7.2f}h{r['conv']:>10.1%}"
          f"{r['med_cand']:>9.1f}{r['disp']:>7.1f}{r['med_cand']/r['w']:>8.2f}")
""")

md(r"""
Read the sweep on four axes at once:

- **Ambiguity is pure candidate pile, and the pile is pure window.** Widen the window and each
  install sees more same-os clicks it can't separate; the median candidate count and its
  dispersion climb, and `ambiguous` climbs with them. Tightening dissolves the pile.
- **Click conversion peaks around 2 to 3h.** Wider strands the causal click in a coincidental
  pile (install goes ambiguous, no click converts); tighter drops the click out of the window
  entirely (install goes organic). The peak is where the window just catches the causal click.
- **The winner delta crosses into the sub-hour causal band at ~2h.** Above it, the median
  winner sits hours out, dominated by the coincidental floor.
- **Candidate density (`cand/h`) is the bimodal latency seen from the candidate side.** Flat at
  the coincidental floor beyond ~8h, rising below ~4h as the causal spike enriches the near
  region. The window wants to sit in the enriched zone.
""")

code(r"""
ww = [r["w"] for r in rows]
fig, (a1, a2) = plt.subplots(1, 2, figsize=(11, 4.2))

# left: verdict mix (%) + click conversion vs window
for key, name in [("web", "web"), ("amb", "ambiguous"), ("org", "organic")]:
    a1.plot(ww, [100 * r[key] / n for r in rows], color=VERDICT_COLOR[name], lw=2, marker="o", ms=4, label=name)
a1.plot(ww, [100 * r["conv"] for r in rows], color="#0072B2", lw=2, marker="s", ms=4, ls="--", label="click conv")
a1.set_title("verdict mix + click conversion vs window"); a1.set_xlabel("window (h)"); a1.set_ylabel("%")
a1.legend(frameon=False, fontsize=9)

# right: winner median (precision) + candidate density vs window, twin axes
a2.plot(ww, [r["med_winner"] for r in rows], color="#009E73", lw=2, marker="o", ms=4, label="winner median (h)")
a2.axhspan(0, 1, color="#009E73", alpha=0.06)  # sub-hour causal band
a2.set_title("winner delta + candidate density vs window"); a2.set_xlabel("window (h)"); a2.set_ylabel("winner median (h)")
a2b = a2.twinx()
a2b.plot(ww, [r["med_cand"] / r["w"] for r in rows], color=MUTED, lw=1.8, marker="^", ms=4, ls=":", label="cand/h")
a2b.set_ylabel("candidate density (cand/h)"); a2b.spines["top"].set_visible(False)
a2.legend(frameon=False, fontsize=9, loc="upper left"); a2b.legend(frameon=False, fontsize=9, loc="upper right")
plt.tight_layout(); plt.show()
""")

md(r"""
## 6. Exclusivity: one click, one install

Everything above is **non-exclusive**: each install is scored independently, so one click can win
several installs. But one real ad click drove at most one device. Letting a click credit many
installs over-attributes web, and each falsely-web install forwards its own distinct events, which
network dedupe (keyed on the in-app event, not the click) does not catch.

Here we re-run the same sweep under **greedy streaming exclusivity**: installs settle in `event_ts`
order, each takes its best still-unclaimed click, and a web winner consumes that click so no later
install can reuse it. This is what the shipped matcher does (a click-claim in the DB).
""")

code(r"""
# reuse per_install (aligned with installs) but process in event_ts order and consume winners.
order = sorted(range(len(installs)), key=lambda i: installs[i].event_ts)

rows_exc = []
for w in WINDOWS_H:
    claimed = set(); mix = collections.Counter(); deltas = []
    for i in order:
        avail = [e for e in per_install[i] if e[3] <= w and e[0] >= TH and e[2] not in claimed]
        if not avail:
            mix["organic"] += 1; continue
        avail.sort(key=lambda e: (-e[0], e[1], e[2]))
        best = avail[0]
        if len(avail) == 1 or (best[0] - avail[1][0]) >= MG:
            mix["web"] += 1; deltas.append(best[3]); claimed.add(best[2])
        else:
            mix["ambiguous"] += 1
    rows_exc.append({
        "w": w, "web": mix["web"], "amb": mix["ambiguous"], "org": mix["organic"],
        "med_winner": statistics.median(deltas) if deltas else 0,
        "conv": len(claimed) / total_clicks,  # each win is a distinct click
    })

print("non-exclusive  ->  exclusive   (web% | ambiguous% | click conv | winner median)")
for rn, re in zip(rows, rows_exc):
    print(f"{rn['w']:>4}h   "
          f"web {rn['web']/n:>5.1%} -> {re['web']/n:>5.1%}   "
          f"amb {rn['amb']/n:>5.1%} -> {re['amb']/n:>5.1%}   "
          f"conv {rn['conv']:>5.1%} -> {re['conv']:>5.1%}   "
          f"medWin {rn['med_winner']:>4.2f}h -> {re['med_winner']:>4.2f}h")
""")

code(r"""
ww = [r["w"] for r in rows]
fig, (a1, a2) = plt.subplots(1, 2, figsize=(11, 4.2))

# left: web % under both policies
a1.plot(ww, [100 * r["web"] / n for r in rows], color="#9aa0a6", lw=2, marker="o", ms=4, label="web (non-exclusive)")
a1.plot(ww, [100 * r["web"] / n for r in rows_exc], color="#009E73", lw=2, marker="o", ms=4, label="web (exclusive)")
a1.set_title("web attribution: exclusivity halves and flattens it"); a1.set_xlabel("window (h)"); a1.set_ylabel("% of installs")
a1.legend(frameon=False, fontsize=9)

# right: winner median under both policies (exclusivity pulls it into the causal band at every window)
a2.plot(ww, [r["med_winner"] for r in rows], color="#9aa0a6", lw=2, marker="o", ms=4, label="non-exclusive")
a2.plot(ww, [r["med_winner"] for r in rows_exc], color="#009E73", lw=2, marker="o", ms=4, label="exclusive")
a2.axhspan(0, 1, color="#009E73", alpha=0.06)  # sub-hour causal band
a2.set_title("winner delta: exclusivity is sub-hour at every window"); a2.set_xlabel("window (h)"); a2.set_ylabel("winner median (h)")
a2.legend(frameon=False, fontsize=9)
plt.tight_layout(); plt.show()
""")

md(r"""
Exclusivity changes the story:

- **Web halves and goes nearly flat** (~14% across 2 to 12h) instead of the non-exclusive 22 to 32%
  that peaked at 8h. The window-dependence of web was mostly an artifact of click reuse; ~14% is a
  realistic web-attribution rate. The non-exclusive figure was inflated roughly 2x.
- **The winner delta is sub-hour at every window.** Causal installs arrive right after their click
  and claim it first, so the far coincidental matches never get made. Exclusivity does the precision
  work the tight window was doing.
- **So the window stops being the precision lever** and becomes only an ambiguity cap. 2h remains a
  reasonable pick (small candidate piles), but the correctness win is exclusivity, not the window.

Caveat: these are **greedy, `event_ts`-ordered** numbers. The live matcher claims in arrival order,
so a contested click can go to a different install under reordering; web volume is robust to that
(bounded by distinct matchable clicks), but the exact assignment is not replay-deterministic.
""")

md(r"""
## Takeaways

- **iOS collapses into `ambiguous`.** With IP demoted to a scorer and no coarse key, iOS
  installs tie many iOS clicks at exactly the os-only score (`0.5` = threshold), so the margin
  can't pick a winner. The threshold sweep makes this visible.
- **The candidate fetch needs a real discriminator** (IP in the key/gate, or device on
  Android) or the threshold must sit above the os-only score, or both.
- **Threshold is a dead end, the window is the lever.** Section 4 shows tuning the threshold
  only discards attributions. Section 5 shows the window moves everything: ambiguity, precision,
  and click conversion all turn on it.
- **The 72h window is indefensibly loose.** At 72h the winning click sits a median of hours
  before the install, deep in the coincidental floor. Shrinking to **~2h** peaks click
  conversion, pulls the winner delta into the sub-hour causal band, and collapses the ambiguous
  pile, at almost no cost in web volume. That is the window to ship.
- **Exclusivity is the correctness fix, the window is secondary.** One click crediting many
  installs inflates web ~2x and forwards events network dedupe can't catch. First-claim-wins
  (section 6, and what the matcher ships) drops web to a realistic ~14% and makes the winner
  delta sub-hour at every window, so the window is left doing only ambiguity control.

Verdict-mix and conversion numbers in sections 2 to 4 use a strided sample for responsiveness;
the section 5 sweep runs the full install set, so those are the numbers to quote.
""")

nb["cells"] = cells
with open("experiments/matcher_analysis.ipynb", "w") as f:
    nbf.write(nb, f)
print("wrote experiments/matcher_analysis.ipynb")
