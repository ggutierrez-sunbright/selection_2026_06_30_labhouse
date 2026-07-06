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
## Takeaways

- **iOS collapses into `ambiguous`.** With IP demoted to a scorer and no coarse key, iOS
  installs tie many iOS clicks at exactly the os-only score (`0.5` = threshold), so the margin
  can't pick a winner. The threshold sweep makes this visible.
- **The candidate fetch needs a real discriminator** (IP in the key/gate, or device on
  Android) or the threshold must sit above the os-only score, or both.
- **The 72h window is loose.** The winner delta concentrates in the first hours.

All numbers are on a strided sample; re-run with a larger `SAMPLE` (or `experiments/matcher_eval.py`
for the full set) to confirm.
""")

nb["cells"] = cells
with open("experiments/matcher_analysis.ipynb", "w") as f:
    nbf.write(nb, f)
print("wrote experiments/matcher_analysis.ipynb")
