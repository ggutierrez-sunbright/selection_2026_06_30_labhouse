# Data

These three CSVs are the inputs your system ingests (via the replay harness). They are
**real, anonymized production data** from a web-to-app subscription funnel.

- `clicks.csv` — landing-page clicks (web): `click_id, ts, campaign_id, ip, user_agent`
- `installs.csv` — app installs: `install_id, device_id, ts, ip, device_model, os_version, platform`
- `in_app_events.csv` — raw base in-app events (join to installs by `device_id`):
  `event_id, device_id, event_name, ts, revenue, currency, properties`.
  `event_name` ∈ `{ trial_started, initial_purchase, renewal, … }`; `properties` carries
  `product_id` / `duration` (e.g. `1w`, `1y`), `period_type`, `store`, `country`.

See the full schema + rules in the top-level `README.md` (§2–§4).

Notes on the data:
- Timestamps are ISO-8601 UTC.
- `ip` (both files), `device_id`, and `campaign_id` are anonymized with a **stable salted
  hash** — equal values stay equal and collisions are preserved, so fingerprinting still
  works. `user_agent`, `device_model`, `os_version` and timestamps are kept verbatim.
- Clicks have a `user_agent` (device/OS must be **parsed** from it); installs have
  `device_model` + `os_version` (no UA). Matching the two is the attribution problem.
- It's raw production data: expect bot/crawler clicks, missing campaign ids, many organic
  installs with no matching click, and multi-currency revenue.
