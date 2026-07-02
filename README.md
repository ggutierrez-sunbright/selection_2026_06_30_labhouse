# Backend Take-Home: Mobile Attribution & Event-Forwarding Pipeline

Thanks for taking the time. This exercise is a slice of a real system we operate: a
**Mobile Measurement Partner** pipeline (think AppsFlyer / Adjust). You'll attribute app
installs to ad clicks, then forward the resulting conversions to several ad networks.

We care about how you reason about **correctness under ambiguity** and **reliability under
load** — not about how much code you can produce. A small system that provably never loses
or double-sends an event beats a large one that "should" work.

**Time budget: ~8 hours.** The scope below is deliberately larger than 8 hours if you do
*everything*. Don't. Nail the **Core**, pick the **Stretch** goals you can defend, and write
down what you skipped and why. We explicitly reward good scoping judgment.

---

## 1. The scenario

You are given three CSVs of anonymized production data:

- `data/clicks.csv` — ad clicks on landing pages.
- `data/installs.csv` — app installs (each carries a post-install `device_id`).
- `data/in_app_events.csv` — events users generate inside the app after installing.

Build a system that:

1. **Ingests** all three sources (a replay harness streams them at you — see §5).
2. **Attributes** each install to the ad click that drove it, using **fingerprinting**
   (there is no shared deterministic id between a click and an install — that's the point).
3. **Forwards** conversions derived from *attributed* installs' in-app events to the **three
   mock ad networks** (§5), applying the **fan-out rules** in §4 (one in-app event can produce
   several conversions — or none).
4. **Stores everything**: raw inputs, attribution results, and what was forwarded.

The system must be **scalable, reliable, idempotent, and lose no event** — and you must be
able to *show* it, not just claim it (see §6).

---

## 2. Data dictionary

> Real anonymized production data. Timestamps (`ts`) are ISO-8601 UTC. `ip`, `device_id`
> and `campaign_id` are stable salted hashes (equal stays equal, collisions preserved);
> `user_agent`, `device_model`, `os_version` are verbatim.

**clicks.csv** — landing-page clicks (web)

| column | notes |
|--------|-------|
| `click_id` | unique id of the click |
| `ts` | click time |
| `campaign_id` | hashed campaign id (nullable — many real clicks lack one) |
| `ip` | hashed client IP |
| `user_agent` | raw UA string — **the only device/OS signal on the click side; you must parse it** |

**installs.csv** — app installs (from the MMP SDK)

| column | notes |
|--------|-------|
| `install_id` | unique id of the install |
| `device_id` | stable device id; **joins to in-app events** |
| `ts` | install time |
| `ip` | hashed device IP at install (often differs from the click IP) |
| `device_model` | e.g. `iPhone17Pro` (normalized marketing model, **not** a UA) |
| `os_version` | e.g. `26.4.1` |
| `platform` | `ios` / `android` |

**in_app_events.csv**

| column | notes |
|--------|-------|
| `event_id` | unique id of the event (your idempotency anchor) |
| `device_id` | joins to an install |
| `event_name` | base subscription events. This sample has `trial_started`, `initial_purchase`, `renewal`; a production feed also carries `cancellation`, etc. |
| `ts` | event time |
| `revenue`, `currency` | present for monetary events; **multi-currency** (raw amounts) |
| `properties` | JSON: `{ "product_id": "...", "period_type": "TRIAL\|NORMAL", "duration": "1w\|1y\|…", "store": "...", "country": "..." }` |

**Linkage by design:** event → install is **deterministic** (`device_id`). install → click
is **probabilistic** (fingerprint). The hard part is the second one.

---

## 3. Attribution rules

There is **no shared id** between a click and an install. You must fingerprint-match them.
The signals don't line up cleanly, which is the whole challenge:

- The click has a **`user_agent`**; the install has **`device_model`** + **`os_version`** +
  **`platform`**. You must parse the UA (e.g. iOS version, device hint) and match it against
  the install's device/OS. IPs are present but **frequently differ** between web and install,
  so treat IP as a weak/supporting signal, not the key.
- Match within an **attribution window** (clicks shortly before the install — the real
  signal is strong device+OS+platform agreement with a small time delta).

Resolve the outcome into one of:

- **`web`** — a single confident match → attributed to that click.
- **`organic`** — no acceptable match → store it; its events are **not** forwarded.
- **`ambiguous`** — multiple plausible candidate clicks and no confident winner → your call
  how to treat it (document it; we look at how you reason about it).

Realities present in the data you must handle: **bot/crawler clicks** (e.g. Facebook
crawler UAs) that must not be attributed; **clicks with no campaign id**; UAs that carry no
device hint (plain Safari) where the match is weaker; and the vast majority of installs
being organic. Reject any click dated **after** its install.

---

## 4. Fan-out rules (two stages)

This is a two-step mapping, and both steps matter.

### Step 1 — in-app event → conversion events

For events belonging to an **attributed** (`web`) install, derive conversions as follows:

| in-app event | conversion(s) to fire |
|--------------|------------------------|
| `trial_started` | `ip_ts` **immediately** **+** `trial_qualified` **3 hours later** |
| `initial_purchase` | `ip_ts` **immediately** **+** `initial_purchase_weekly` **or** `initial_purchase_yearly`, by product type |

Details that matter:

- **`ip_ts` fires for both** `trial_started` and `initial_purchase`.
- **`trial_qualified` is delayed 3 hours** after the trial start — a **durable scheduled
  send**, not an inline one. It must still fire after a crash/restart, must not fire twice,
  and — a design question to reason about, even though this sample carries no `cancellation`
  events — should it still fire if the trial *were* cancelled within the 3h?
- **Weekly vs yearly** comes from the product (`properties.product_id` / `duration`, e.g.
  `…_1w…` → weekly, `…_1y…` → yearly). Some products have **no parseable duration** — decide
  and document how you handle them.
- Other in-app events (`renewal`; in a production feed also `cancellation`, etc.) have **no**
  fan-out — they're stored, not forwarded.
- Events from **organic** / **ambiguous** installs, or more than **30 days** after the
  install, are stored but **not** forwarded.

> Because the input is the *raw* base events, a single `trial_started` produces a `trial_qualified`
> three hours later that has **no corresponding input row** — your system must generate and
> durably schedule it.

### Step 2 — deliver each conversion to all three ad networks

There are **three** ad networks (`meta`, `tiktok`, `google`), each with its own endpoint,
auth token, rate limit, and failure profile (§5). **Every conversion goes to all three**
(`POST /networks/<net>/events`). The networks are independent failure domains: one being
**down or rate-limited must not block, slow, or duplicate** delivery to the others — that
isolation is explicitly graded.

**On exactly-once:** each network deduplicates on the conversion's **`event_id`**, exactly
like Meta CAPI / TikTok Events API — so you do **not** build a dedupe store. Your job is to
stamp every conversion with a **stable `event_id`** (the same value whenever the same
conversion is re-derived — on retry, replay, or after a crash) and to **lose no conversion**
before delivery. Distinct conversions need distinct ids (one `initial_purchase` yields both
an `ip_ts` and an `initial_purchase_weekly`); the **same** conversion sent to two networks
reuses its id (each network dedupes independently). You choose each network's payload shape.

---

## 5. What we provide to run against

Everything is stdlib Python, shipped via Docker. No setup beyond Docker (or Python 3).

**Mock ad-network API** (`mock-adnetwork/`, see its README): your forwarding targets — the
three networks behind one server. Each network requires its own bearer token, **deduplicates
on the conversion's `event_id`** independently (like a real ad network), rate-limits you, and
randomly returns `429` / `5xx` / timeouts. Any network may also be fully **down**. Inspect
what landed per network.

```bash
docker compose up mock-adnetwork      # serves http://localhost:8080
# POST /networks/<meta|tiktok|google>/events     <- forward here
# GET  /networks/<net>/received                  <- that network's deduped ledger
# GET  /received                                 <- all three at once
```

**Replay harness** (`replay/`, see its README): streams the CSVs at your ingestion endpoint
at a configurable rate, with optional duplicates / reordering / late clicks.

```bash
python3 replay/feed.py --data-dir data --target http://localhost:9000/ingest \
    --rate 200 --duplicate-rate 0.1 --out-of-order 20 --late-clicks 0.1
```

You build the bit in the middle: ingestion → attribution → fan-out → idempotent delivery →
storage.

---

## 6. Requirements

### Core (must work end-to-end)
- Ingest all three sources from the replay harness.
- Fingerprint attribution (§3): parse the `user_agent`, match device/OS/platform within a
  short time window, reject future clicks, don't attribute bots; classify each install as
  `web` / `organic` / `ambiguous`.
- Apply both fan-out stages (§4) and deliver **every conversion to all three networks** with
  **retry + backoff**.
- **Stable `event_id`s + no loss**: stamp each conversion with a stable id so the networks'
  dedupe collapses retries/replays; re-running the same input must produce **no duplicate**
  and **no missing** conversions at any network (verify against each `/networks/<net>/received`).
- **Store everything**: raw events, attribution decisions, and a delivery log. You choose the
  store; state the access patterns it serves.
- Runs cleanly against the harness *with duplicates on* without sending duplicates downstream.

### Stretch (pick what you can defend — this is where strong candidates separate)
- **No loss across a crash:** kill the process mid-run, restart, and finish with **zero loss
  and zero double-send**.
- **Backpressure:** honor `429` / `Retry-After`; degrade gracefully under the rate limit.
- **Per-network failure isolation:** one network being down or throttled must not block,
  slow, or duplicate delivery to the others (independent queues / dead-lettering per network).
- **Late-arriving clicks:** a click that arrives after its install (within the window) still
  attributes correctly (re-attribution).
- **Scale:** describe and, where feasible, demonstrate horizontal scaling (e.g. partitioning by
  `device_id` / fingerprint). Include rough throughput numbers.
- **Observability:** metrics for ingest lag, delivery success/failure, dead-letter handling.

---

## 7. Deliverables

1. **Source code** + instructions to run it end-to-end against the provided tooling.
2. **`DECISIONS.md`** (we read this first), covering:
   - Your attribution design, and your **`event_id` scheme** — why it's stable across
     retries/replay/crash so the networks' dedupe gives exactly-once.
   - How you guarantee **no conversion is lost** before delivery, and where it could break.
   - How this scales to **100×** the input rate, and what you'd change for production.
   - What you intentionally skipped and why.
3. **Tests** for the tricky logic (attribution edge cases, the +3h scheduled send,
   weekly/yearly product parsing, dedupe on `event_id`).
4. Use **any stack you like** — pick what lets you best demonstrate the properties above.

## 8. How we'll evaluate

We run your system against the harness (including the duplicate/crash scenarios) and inspect
the mock's `/received` ledger. We're checking that what *should* be forwarded was forwarded
**exactly once**, that ambiguous attribution is resolved correctly, and that your `DECISIONS.md`
reasoning matches what the code actually does. Clear, correct, and well-scoped beats broad and
shaky.

Good luck — and tell us what you'd have done with more time.
