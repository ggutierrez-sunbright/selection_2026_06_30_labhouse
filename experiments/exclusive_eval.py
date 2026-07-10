"""explore click-exclusive attribution: greedy streaming vs global best-score. NOT part of the app.

The live matcher scores every install independently, so one click can win many installs. Under
exclusivity a click credits at most one install. WHO gets a contested click depends on policy;
this harness implements and crosses two:

  - greedy (streaming): installs processed in event_ts order; each takes its best still-unclaimed
    candidate; a WEB winner is consumed so no later install can use it. This is what a real
    streaming consumer would do - first install to convert on a click keeps it.

  - global best-score: with full hindsight, each click is credited to the install where it scores
    highest (argmax over all installs; ties -> earliest install, then id). Exact optimum of
    "maximize total assigned confidence subject to each click used once" (installs uncapped, so
    each still derives its own verdict normally). Order-independent.

  - optimal (scipy): the true max-weight 1:1 bipartite matching install<->click (each install one
    click, each click one install, maximize total confidence). The upper bound on total credit
    under exclusivity - greedy is a known ~2-approx of this. A 1:1 matching gives each matched
    install exactly one click, so there is no ambiguous here (web or organic only).

Then it crosses the policies: verdict split, total winner confidence, and where they disagree.

usage:
    uv run python experiments/exclusive_eval.py [threshold] [limit]
"""

import collections
import csv
import sys
import time
from datetime import datetime, timedelta

from attribution_engine.config import settings
from attribution_engine.matcher.fingerprint import Fingerprint, install_fingerprint, parse_click
from attribution_engine.matcher.models import Verdict
from attribution_engine.matcher.scoring import Attribution, attribute, build_gates, build_scorers

DATA = "data"
Decision = tuple[Verdict, str | None, float]  # verdict, winning click, winner confidence


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def load_clicks() -> dict[str, Fingerprint]:
    out: dict[str, Fingerprint] = {}
    with open(f"{DATA}/clicks.csv") as f:
        for r in csv.DictReader(f):
            fp = parse_click(r["click_id"], _ts(r["ts"]), r["ip"] or None, r["user_agent"] or None)
            out[fp.id] = fp
    return out


def load_installs() -> list[Fingerprint]:
    out: list[Fingerprint] = []
    with open(f"{DATA}/installs.csv") as f:
        for r in csv.DictReader(f):
            out.append(
                install_fingerprint(
                    r["install_id"], _ts(r["ts"]), r["platform"] or None,
                    r["os_version"] or None, r["device_model"] or None, r["ip"] or None,
                )
            )
    return out


def _winner_conf(res: Attribution) -> float:
    if res.winning_click_id is None:
        return 0.0
    return next(e.confidence for e in res.edges if e.click_id == res.winning_click_id)


def summarize(label: str, per: dict[str, Decision], n: int) -> None:
    verd: collections.Counter[str] = collections.Counter(d[0].value for d in per.values())
    conf = sum(d[2] for d in per.values())
    print(f"\n{label}")
    for v in ("web", "ambiguous", "organic"):
        if verd[v]:
            print(f"  {v:10} {verd[v]:6}  {verd[v] / n:.1%}")
    print(f"  total winner confidence: {conf:.1f}")


def main() -> None:
    th = float(sys.argv[1]) if len(sys.argv) > 1 else settings.matcher.match_threshold
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else 0

    clicks = load_clicks()
    all_clicks = list(clicks.values())
    installs = load_installs()
    if limit:
        installs = installs[:limit]
    n = len(installs)

    m = settings.matcher
    gates, scorers = build_gates(m), build_scorers(m)
    mg = m.match_margin
    recency = timedelta(hours=m.recency_tiebreak_hours)
    print(f"clicks: {len(clicks)}   installs: {n}   threshold: {th}  (margin {mg})")

    # one expensive pass: independent attribution over all clicks; keep each install's qualifying
    # candidate set so both policies can re-derive cheaply.
    base: list[tuple[Fingerprint, Attribution]] = []
    t0 = time.monotonic()
    for inst in installs:
        base.append((inst, attribute(inst, all_clicks, gates, scorers, th, mg, recency_margin=recency)))
    print(f"baseline scored in {time.monotonic() - t0:.1f}s")

    base_per: dict[str, Decision] = {
        inst.id: (r.verdict, r.winning_click_id, _winner_conf(r)) for inst, r in base
    }

    # ---- greedy streaming: event_ts order, consume the winner on web ----
    def greedy() -> dict[str, Decision]:
        claimed: set[str] = set()
        per: dict[str, Decision] = {}
        for inst, b in sorted(base, key=lambda ib: (ib[0].event_ts, ib[0].id)):
            avail = [clicks[e.click_id] for e in b.edges if e.click_id not in claimed]
            ex = attribute(inst, avail, gates, scorers, th, mg, recency_margin=recency)
            per[inst.id] = (ex.verdict, ex.winning_click_id, _winner_conf(ex))
            if ex.verdict is Verdict.WEB and ex.winning_click_id is not None:
                claimed.add(ex.winning_click_id)
        return per

    # ---- global best-score: each click credited to its highest-scoring install ----
    def global_best() -> dict[str, Decision]:
        # click_id -> (best_conf, earliest_ts, install_id)
        owner: dict[str, tuple[float, datetime, str]] = {}
        for inst, b in base:
            for e in b.edges:
                cur = owner.get(e.click_id)
                cand = (e.confidence, inst.event_ts, inst.id)
                if cur is None or cand[0] > cur[0] or (cand[0] == cur[0] and (cand[1], cand[2]) < (cur[1], cur[2])):
                    owner[e.click_id] = cand
        owned: dict[str, list[str]] = collections.defaultdict(list)
        for cid, (_, _, iid) in owner.items():
            owned[iid].append(cid)
        per: dict[str, Decision] = {}
        for inst, _b in base:
            avail = [clicks[cid] for cid in owned.get(inst.id, ())]
            ex = attribute(inst, avail, gates, scorers, th, mg, recency_margin=recency)
            per[inst.id] = (ex.verdict, ex.winning_click_id, _winner_conf(ex))
        return per

    # ---- optimal: true max-weight 1:1 bipartite matching (scipy) ----
    def optimal() -> dict[str, Decision]:
        import numpy as np
        from scipy.sparse import csr_matrix
        from scipy.sparse.csgraph import min_weight_full_bipartite_matching

        insts = [(inst, b) for inst, b in base if b.edges]
        click_ix: dict[str, int] = {}
        rows: list[int] = []
        cols: list[int] = []
        data: list[float] = []
        conf_at: dict[tuple[int, int], tuple[float, str]] = {}
        for ri, (_inst, b) in enumerate(insts):
            for e in b.edges:
                ci = click_ix.setdefault(e.click_id, len(click_ix))
                rows.append(ri)
                cols.append(ci)
                data.append(-e.confidence)  # minimize -conf == maximize conf
                conf_at[(ri, ci)] = (e.confidence, e.click_id)
        c = len(click_ix)
        r = len(insts)
        for ri in range(r):  # one dummy col per install: tiny positive cost = stay organic
            rows.append(ri)
            cols.append(c + ri)
            data.append(1e-6)
        mat = csr_matrix((np.array(data), (np.array(rows), np.array(cols))), shape=(r, c + r))
        row_ind, col_ind = min_weight_full_bipartite_matching(mat)

        per: dict[str, Decision] = {inst.id: (Verdict.ORGANIC, None, 0.0) for inst, _ in base}
        for ri, ci in zip(row_ind, col_ind):
            if ci < c:  # matched to a real click
                conf, cid = conf_at[(ri, ci)]
                per[insts[ri][0].id] = (Verdict.WEB, cid, conf)
        return per

    g_per = greedy()
    gb_per = global_best()
    o_per = optimal()

    summarize("baseline (independent):", base_per, n)
    summarize("greedy (streaming, event_ts order):", g_per, n)
    summarize("global best-score (per-click argmax):", gb_per, n)
    summarize("optimal (max-weight 1:1 matching):", o_per, n)

    # ---- cross the two exclusive policies ----
    diff = [iid for iid in g_per if g_per[iid][:2] != gb_per[iid][:2]]
    both_web = sum(1 for iid in g_per if g_per[iid][0] is Verdict.WEB and gb_per[iid][0] is Verdict.WEB)
    both_web_same = sum(
        1 for iid in g_per
        if g_per[iid][0] is Verdict.WEB and gb_per[iid][0] is Verdict.WEB and g_per[iid][1] == gb_per[iid][1]
    )
    web_only_g = sum(1 for iid in g_per if g_per[iid][0] is Verdict.WEB and gb_per[iid][0] is not Verdict.WEB)
    web_only_gb = sum(1 for iid in gb_per if gb_per[iid][0] is Verdict.WEB and g_per[iid][0] is not Verdict.WEB)
    print("\ngreedy vs global best-score:")
    print(f"  installs with different outcome: {len(diff)}  ({len(diff) / n:.1%})")
    print(f"  both web:                        {both_web}   (same winning click: {both_web_same})")
    print(f"  web only under greedy:           {web_only_g}")
    print(f"  web only under global best:      {web_only_gb}")
    # ---- gap of each policy vs the optimal matching (upper bound) ----
    def web_and_conf(per: dict[str, Decision]) -> tuple[int, float]:
        return sum(1 for d in per.values() if d[0] is Verdict.WEB), sum(d[2] for d in per.values())

    (gw, gc), (bw, bc), (ow, oc) = web_and_conf(g_per), web_and_conf(gb_per), web_and_conf(o_per)
    print("\nvs optimal matching (upper bound):")
    print(f"  {'policy':<14} {'web':>7} {'conf':>9} {'conf % of opt':>14}")
    for name, w, cf in (("greedy", gw, gc), ("global-best", bw, bc), ("optimal", ow, oc)):
        print(f"  {name:<14} {w:>7} {cf:>9.1f} {cf / oc:>13.1%}")
    print(f"\n{n} installs total")


if __name__ == "__main__":
    main()
