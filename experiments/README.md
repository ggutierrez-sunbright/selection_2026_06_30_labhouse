# experiments

Throwaway harnesses for probing the matcher against the sample data. **Not part of the
app** - nothing in `src/` imports from here. These exist to answer "how well do the current
rules actually work?" before we commit to the real DB-backed candidate fetch.

## matcher_eval.py

Runs the real matcher (`fingerprint` + `strategies` + `scoring`) over `data/clicks.csv` and
`data/installs.csv` and writes per-install verdicts to a CSV.

```
uv run python experiments/matcher_eval.py [out.csv] [limit]
```

It cross-compares every click with every install (no coarse candidate key), so the strategy
gates do all the narrowing. `O(clicks x installs)` - a couple of minutes for the full set.

### what the last full run showed (window 72h, threshold 0.5, margin 0.1)

```
ambiguous  70.0%   organic  20.5%   web  9.5%
```

70% ambiguous: with IP demoted to a scorer and no coarse key, iOS installs tie against many
iOS clicks at exactly the os-only score (0.5 = threshold), so the margin can't pick a winner.
Signal for the design: the candidate key/gate needs a real discriminator (IP, or device on
android), or the threshold must not let os-only matches qualify. Compare an IP-keyed join,
which swings the other way (~96% organic) because click and install IPs rarely line up.

That "iOS has no device discriminator" gap is what `device_signal_eval.py` (below) closes.

## device_signal_eval.py

Measures the attribution lift from the device-model matching work. Three device-scorer
regimes, evaluated in ONE cross-compare pass (only the device sub-score differs per pair, so
os/ip/gates are computed once and three confidences are derived):

- `exact` - device match must be string-exact (the original scorer)
- `samsung` - + same-base-model credit for samsung region/carrier SKUs (`sm-s938u` ~ `sm-s938u1`)
- `ios` - + apple hardware-id -> marketing-name map (`iphone18,2` ~ `iphone17promax`)

```
uv run python experiments/device_signal_eval.py [limit]
```

### what the last full run showed (window 72h, threshold 0.5, margin 0.1)

```
regime           web     ambiguous     organic
exact         3554  9.5%  26184 70.0%  7682 20.5%
samsung       3626  9.7%  26112 69.8%  7682 20.5%
ios           8015 21.4%  22559 60.3%  6846 18.3%

WEB attributions: exact 3554 -> ios 8015  (+4461, +125.5%)
```

The `exact` row reproduces `matcher_eval.py`'s baseline exactly, which validates the harness.

- **samsung** moves almost nothing (+72 web, 84 installs): the logic fires, but this dataset
  has only ~118 android clicks vs ~10k iOS, so there is barely any android to lift. On an
  android-heavy source the base-model credit would matter more.
- **ios** is the large win (+4389 web over samsung, 5754 installs change verdict). iOS was
  the 70%-ambiguous population - os-only ties with no way to break them. Mapping the click's
  hardware id onto the install's marketing name adds the missing discriminator, so those ties
  resolve into web and `ambiguous` drains from 70% to 60%.

Caveat: device_model weight is 0.35, so a device match alone never forces a verdict - it tips
os/ip candidates over the threshold and margin. These numbers use the production weights.
`iphone18,5` (~0.4% of iOS click volume) and iPads are intentionally left unmapped, so this is
a floor, not a ceiling.

### Darwin -> iOS os_major fallback (validated, neutral - do not re-test for a lift)

`fingerprint._darwin_ios_major` recovers the iOS major from native-app UAs (Instagram/Facebook,
`CFNetwork/... Darwin/25.4.0`) that carry no "iOS xx" token - ua-parser doesn't map Darwin 25
(iOS renumbered to year-based 26). 81 such clicks; 70 gain a valid `os_major` (Darwin 25 -> iOS
26). Before the fix they were unusable: `os_major=None` capped confidence at `0.35*device < 0.5`
threshold, so they could never qualify.

**Aggregate impact on this dataset: none.** A full `matcher_eval` run before vs after is
byte-identical (web 71.0% / ambiguous 10.7% / organic 18.3%): 0 verdict changes, 0 winning-click
changes, 2 installs gain a single non-decisive qualifying edge. The recovered clicks now qualify
but never win - the iOS click stream is dense enough that a better or more-recent non-Darwin
click always takes the install, and the 1h recency tiebreak won't pick a Darwin click unless it
is the most recent by >=1h. Keep it as a correctness/robustness fix (it repairs a real parse
gap and would matter if traffic skewed toward native-app UAs), but don't expect it to move the
numbers here.

## window_sweep.py

Sweeps the attribution window for the current (ios-map) scorer in one pass, deriving each
window's verdict split by filtering candidates on their click->install delta.

```
uv run python experiments/window_sweep.py
```

```
window     web     ambiguous     organic
  72h   8015 21.4%  22559 60.3%  6846 18.3%
  24h  10643 28.4%  17893 47.8%  8884 23.7%
  12h  11920 31.9%  14420 38.5% 11080 29.6%
   8h  12027 32.1%  12951 34.6% 12442 33.2%   <- web peak
   6h  11945 31.9%  12006 32.1% 13469 36.0%
   3h  11110 29.7%   9990 26.7% 16320 43.6%
   1h   9356 25.0%   6125 16.4% 21939 58.6%
```

Ambiguous falls monotonically as the window shrinks (fewer stale candidates to tie against).
Web peaks on a broad plateau at ~6-12h (max at 8h), then reverses below ~6h as the window
starts slicing off real matches (organic climbs). 72h is too loose - it manufactures ties.

## matcher_probe.py

One pass, caches everything to `experiments/out/` so downstream analysis never recomputes:
`per_install.csv` (verdict + candidate cardinality + confidences + winner delta per install),
`web_latency.csv` (winning-click->install delta for every WEB install), `ambiguous.csv`
(tied-set size + tied-click time deltas per ambiguous install).

```
uv run python experiments/matcher_probe.py
```

Findings:

- **Ambiguous cardinality is enormous.** A typical ambiguous install qualifies against a
  **median 68** candidate clicks (mean 83, max 298); 74% have 20+. Of those ~6 are truly tied
  at the top (within the margin). The os-only score clears threshold, so an iOS install ties
  every same-os click in the window.
- **Tied clicks are spread across ~2 days, not clustered:** median time spread within a tied
  set is **51h**; only **1.2%** sit within 1h of each other. Ambiguity is coincidental old
  clicks scoring identically, not duplicate clicks from one session.
- **Click->install latency is bimodal**, two cleanly separable populations:
  - *causal* (~18%, <1h): median **~36 seconds**, sharp exponential decay - a user acting on
    a click.
  - *coincidental* (~82%, >=1h): **uniform** across the window (SLOW>=8h has mean 39.9h vs
    Uniform(8,72)'s 40.0, skew ~0). Uniform-in-time = no causal link; this population stretches
    to fill whatever window you set. Only the sub-hour spike is trustworthy.
- **Attributed (WEB) delta percentiles:** p10 0.02h, p25 5.6h, p50 26.4h, p75 49h, p90 64h -
  mean/median are meaningless midpoints between the two clumps.

## threshold_sweep.py

Sweeps the qualify threshold and measures a last-touch (recency) tiebreak counterfactual.

```
uv run python experiments/threshold_sweep.py   # -> experiments/out/threshold_sweep.csv
```

```
thresh     web     ambiguous     organic
  0.40  8015 21.4%  22559 60.3%  6846 18.3%
  0.50  8015 21.4%  22559 60.3%  6846 18.3%   <- prod
  0.55  7218 19.3%  20400 54.5%  9802 26.2%
  0.70  6515 17.4%  18888 50.5% 12017 32.1%
```

Threshold tuning is a dead end: flat from 0.40-0.50 (scores are quantized), and raising it
past the os-only score (0.5) just *discards* attributions (web drops, organic rises) without
resolving any tie. The missing discriminator is not a threshold problem.

**Last-touch counterfactual** (break each ambiguous tie by most-recent click): resolves all
22,559 ambiguous into web, and **82.3%** have a clear (>=1h) recency gap between the top two
tied clicks (median gap 6.6h). Recency is the discriminator the scorers lack.

## recency tiebreak (shipped) - the last-touch mechanism, quantified

The counterfactual above became a real knob: `MatcherSettings.recency_tiebreak_hours` (default
1.0), applied in `scoring.attribute`. When the top candidates tie on confidence (would-be
ambiguous), the most-recent click wins if it leads the runner-up by at least that gap; clicks
closer than that stay ambiguous.

Two forms were prototyped; the sweep decided between them:

- **As a weighted scorer** (`exp(-dt/tau)` folded into confidence) - *rejected.* Decay drops
  far matches below threshold into **organic**, not web (organic ballooned to 25-46%). It
  demotes coincidences but doesn't resolve ties.
- **As a tiebreak on the would-be-ambiguous set** - *shipped.* Qualification is untouched, so
  organic is unchanged; only the ambiguous pile is split.

Recency-margin sweep (tiebreak form, threshold 0.5, window 72h):

```
rec.margin     web     ambiguous     organic
 baseline   8015 21.4%  22559 60.3%  6846 18.3%
     0.0h  30574 81.7%      0  0.0%  6846 18.3%
     1.0h  26580 71.0%   3994 10.7%  6846 18.3%   <- default
     2.0h  24271 64.9%   6303 16.8%  6846 18.3%
```

The full `matcher_eval.py` run (real `attribute`, recency 1h) confirms **web 71.0% / ambiguous
10.7% / organic 18.3%** - organic identical to baseline, ambiguous drained into web.

Two asterisks on that 71%:
- It's a **ceiling** - the full-replay number (see streaming caveats below).
- Last-touch is a **policy, not ground truth.** The bimodal split says ~18% of matches are
  sub-hour causal and the rest is uniform coincidence; last-touch credits the *most recent*
  click, the industry-standard model, but that is not a proven cause. 71% web != 71% correct.

## streaming caveats - offline harness vs the real consumer

The harnesses cross-compare each install against **every** click in the file, matching purely
on `event_ts` via the gates (`FutureClickGate`, `TimeWindowGate`) - no notion of arrival order.
That is deliberate but means the numbers assume *perfect knowledge*: every click that will ever
arrive is present when each install is scored. Three gaps between that and the live consumer:

1. **No candidate key.** The harness scores against all prior clicks (median 68 candidates).
   Production fetches candidates with a DB query keyed on platform + time window (+ ideally
   model/os_major); same verdict logic, far fewer rows. Contract in `matcher/store.py`
   (`MatchStore.candidate_clicks`).
2. **Out-of-order clicks.** A click can be *delivered* after an install whose `ts` it still
   precedes. Online, that install was already scored without it and may be wrong (settled
   organic, or - because of last-touch - has a stale winner). Reaching the harness's ceiling
   requires **backward re-attribution**: a late click re-scores the installs it could belong to
   (`MatchStore.settled_installs_for`, wired in `consumer.on_click`).
3. **Verdicts are revisable.** Because (2) can flip a verdict after it's written,
   `save_attribution` overwrites rather than appends, and any event fanned out on a `web`
   verdict must be retractable if a late click flips that install away from `web`.

## limits of the gate+scorer strategy, and next steps

The probes converge on one root cause: **there is no identity join key.** os + model + os_major
is a coarse fingerprint shared by thousands of devices, so within the window dozens of
unrelated clicks are genuinely indistinguishable. Tuning weights/threshold cannot separate
clicks that are equal on every signal. Concretely:

1. **Time is only a gate, not a signal.** ✅ *Done* - shipped as the last-touch recency
   tiebreak (see above): ambiguous 60% -> 11%, web 21% -> 71%, organic unchanged. The weighted
   `exp(-dt/tau)` scorer form was tried and rejected (it inflated organic).
2. **Window is too wide.** Independently, tighten to the causal timescale (~8h here) so the
   uniform coincidence tail never enters. Make it a per-platform tunable.
3. **IP is a binary scorer but its rarity is the signal.** A NAT/carrier IP shared by 500
   clicks is worthless; a rare IP on one click is near-proof. *Next step:* IDF-weight IP by
   its click frequency instead of a flat 0/1. (Note the current 0.15 IP weight already exceeds
   the 0.10 margin, so a lone IP match resolves before it can go ambiguous - which is why an
   explicit "unique IP tiebreak" only recovers 5 installs; the scorer already does it.)
4. **No deterministic pre-join.** Production MMPs match on a device/vendor id (IDFV/GAID) or a
   fingerprint hash *before* probabilistic scoring. The data has none, but a coarse candidate
   **key** (platform+model+os_major) would at least bucket the search and let recency+IP rank
   within the bucket, instead of cross-comparing everything. *Contract stubbed* in
   `matcher/store.py`; the query is where the key lives.
5. **Ambiguous is treated as a verdict; it should be a signal-quality alarm.** 60% ambiguous
   is not "we're unsure," it's "we lack a discriminator." Options: last-touch to a single
   winner, or **fractional attribution** (split credit across the tied set) rather than
   dropping the install.
6. **Longer term: a learned, calibrated model.** The sub-hour spike vs uniform tail is a clean
   positive/negative labeling for training a logistic model on (dt, ip_match, ip_rarity,
   device_match, os_match). It would replace hand-tuned weights with calibrated probabilities
   and a principled threshold.
