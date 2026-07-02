#!/usr/bin/env python3
"""
Mock Ad-Network API — THREE independent, deliberately hostile downstreams.

You forward attributed conversions to three ad networks: `meta`, `tiktok`, `google`.
Each one is its OWN failure domain: separate auth token, separate rate limit, separate
random-failure profile, separate dedupe ledger, and can be individually taken DOWN. One
network being unavailable must NOT block delivery to the others — that isolation is part
of what we grade.

Endpoints
---------
POST /networks/<net>/events            (net = meta | tiktok | google)
    Headers:
        Authorization: Bearer <that network's token>   (required -> 401)
        Content-Type: application/json
    Body: JSON with an "event_id" field (required -> 400). The rest is stored verbatim.
    Responses: 200 {"status":"accepted","duplicate":bool}
               400 / 401 / 429 (Retry-After) / 500 / 503 / hang  (per that net's config)
               503 always, if that network is configured DOWN

GET  /networks/<net>/received   -> that network's deduped ledger (array)
GET  /networks/<net>/stats      -> that network's counters
GET  /received                  -> {"meta":[...], "tiktok":[...], "google":[...]}
GET  /stats                     -> {"meta":{...}, ...}
POST /reset                     -> clears ALL ledgers (Authorization: Bearer <ADMIN_TOKEN>)

--- DEDUPE: what it does (just like a real ad network) -----------------------
Each network deduplicates on the event's own `event_id`, exactly like Meta CAPI /
TikTok Events API. The FIRST time a network sees an `event_id` it stores the event; every
later request carrying the same `event_id` is ignored (returns `duplicate: true`, still
200). So the candidate does NOT build their own dedupe — they just send each conversion
with a stable `event_id`, and retries / replays / crash-resends collapse to one.
Dedupe is per network (the same event_id sent to `meta` and `google` is recorded once at
each), and lasts the life of the process.
-----------------------------------------------------------------------------
"""
import json
import os
import random
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Per-network defaults. Override any value with env NET_<NET>_<FIELD>, e.g.
# NET_GOOGLE_DOWN=1, NET_META_RPS=20, NET_TIKTOK_F5XX=0.2.
NETWORK_DEFAULTS = {
    "meta":   {"TOKEN": "meta-token",   "RPS": "50", "F429": "0.05", "F5XX": "0.05", "FTIMEOUT": "0.02", "DOWN": "0"},
    "tiktok": {"TOKEN": "tiktok-token", "RPS": "50", "F429": "0.05", "F5XX": "0.05", "FTIMEOUT": "0.02", "DOWN": "0"},
    "google": {"TOKEN": "google-token", "RPS": "30", "F429": "0.08", "F5XX": "0.05", "FTIMEOUT": "0.02", "DOWN": "0"},
}
GLOBAL_DEFAULTS = {
    "MOCK_PORT": "8080",
    "ADMIN_TOKEN": "admin-token",
    "TIMEOUT_SLEEP_SECS": "10",
    "RETRY_AFTER_SECS": "1",
    "DISABLE_CHAOS": "0",
}


def gcfg(key):
    return os.environ.get(key, GLOBAL_DEFAULTS[key])


def ncfg(net, field):
    return os.environ.get("NET_%s_%s" % (net.upper(), field), NETWORK_DEFAULTS[net][field])


class Ledger:
    def __init__(self):
        self._lock = threading.Lock()
        self._by_key = {}
        self._order = []
        self.requests = self.duplicates = 0
        self.fail_429 = self.fail_5xx = self.fail_timeout = 0
        self.unauthorized = self.bad_request = self.down_rejected = 0

    def record(self, key, body):
        with self._lock:
            if key in self._by_key:
                self.duplicates += 1
                return False
            self._by_key[key] = body
            self._order.append(key)
            return True

    def received(self):
        with self._lock:
            return [{"event_id": k, "event": self._by_key[k]} for k in self._order]

    def stats(self):
        with self._lock:
            return {"requests": self.requests, "accepted_unique": len(self._by_key),
                    "duplicates": self.duplicates, "fail_429": self.fail_429,
                    "fail_5xx": self.fail_5xx, "fail_timeout": self.fail_timeout,
                    "unauthorized": self.unauthorized, "bad_request": self.bad_request,
                    "down_rejected": self.down_rejected}

    def reset(self):
        with self._lock:
            self.__init__()


class RateLimiter:
    def __init__(self, rps):
        self._lock = threading.Lock()
        self._rps = max(1, int(rps))
        self._window = self._count = 0

    def allow(self, now_s):
        with self._lock:
            w = int(now_s)
            if w != self._window:
                self._window, self._count = w, 0
            if self._count >= self._rps:
                return False
            self._count += 1
            return True


NETWORKS = list(NETWORK_DEFAULTS.keys())
LEDGERS = {n: Ledger() for n in NETWORKS}
LIMITERS = {n: RateLimiter(ncfg(n, "RPS")) for n in NETWORKS}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code, payload, extra_headers=None):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        sys.stderr.write("[mock] " + (format % args) + "\n")

    def _route(self):
        return [p for p in self.path.split("?")[0].strip("/").split("/") if p]

    # --- GET ---------------------------------------------------------------
    def do_GET(self):
        parts = self._route()
        if parts == ["received"]:
            return self._send(200, {n: LEDGERS[n].received() for n in NETWORKS})
        if parts == ["stats"]:
            return self._send(200, {n: LEDGERS[n].stats() for n in NETWORKS})
        if parts == ["health"]:
            return self._send(200, {"status": "ok", "networks": NETWORKS})
        if len(parts) == 3 and parts[0] == "networks" and parts[1] in NETWORKS:
            net, tail = parts[1], parts[2]
            if tail == "received":
                return self._send(200, LEDGERS[net].received())
            if tail == "stats":
                return self._send(200, LEDGERS[net].stats())
        self._send(404, {"error": "not found"})

    # --- POST --------------------------------------------------------------
    def do_POST(self):
        parts = self._route()
        if parts == ["reset"]:
            if self.headers.get("Authorization", "") != "Bearer " + gcfg("ADMIN_TOKEN"):
                return self._send(401, {"error": "unauthorized"})
            for n in NETWORKS:
                LEDGERS[n].reset()
            return self._send(200, {"status": "reset", "networks": NETWORKS})
        if len(parts) == 3 and parts[0] == "networks" and parts[2] == "events":
            net = parts[1]
            if net not in NETWORKS:
                return self._send(404, {"error": "unknown network", "networks": NETWORKS})
            return self._handle_event(net)
        self._send(404, {"error": "not found"})

    def _handle_event(self, net):
        led = LEDGERS[net]
        led.requests += 1
        chaos = gcfg("DISABLE_CHAOS") != "1"

        if self.headers.get("Authorization", "") != "Bearer " + ncfg(net, "TOKEN"):
            led.unauthorized += 1
            return self._send(401, {"error": "unauthorized", "network": net})

        # Whole network is down -> isolated failure the candidate must route around.
        if ncfg(net, "DOWN") == "1":
            led.down_rejected += 1
            return self._send(503, {"error": "network_down", "network": net})

        if not LIMITERS[net].allow(time.time()):
            led.fail_429 += 1
            return self._send(429, {"error": "rate_limited", "network": net},
                              {"Retry-After": gcfg("RETRY_AFTER_SECS")})

        if chaos:
            r = random.random()
            ft, f429, f5xx = (float(ncfg(net, "FTIMEOUT")), float(ncfg(net, "F429")),
                              float(ncfg(net, "F5XX")))
            if r < ft:
                led.fail_timeout += 1
                time.sleep(float(gcfg("TIMEOUT_SLEEP_SECS")))
                try:
                    self._send(504, {"error": "gateway_timeout"})
                except Exception:
                    pass
                return
            if r < ft + f429:
                led.fail_429 += 1
                return self._send(429, {"error": "throttled", "network": net},
                                  {"Retry-After": gcfg("RETRY_AFTER_SECS")})
            if r < ft + f429 + f5xx:
                led.fail_5xx += 1
                return self._send(random.choice([500, 503]), {"error": "transient"})

        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            led.bad_request += 1
            return self._send(400, {"error": "invalid_json"})

        key = body.get("event_id")
        if not key:
            led.bad_request += 1
            return self._send(400, {"error": "missing_event_id"})

        first = led.record(key, body)
        self._send(200, {"status": "accepted", "duplicate": not first, "network": net})


def main():
    port = int(gcfg("MOCK_PORT"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    for n in NETWORKS:
        sys.stderr.write("[mock] %-7s token=Bearer %-12s rps=%s down=%s\n"
                         % (n, ncfg(n, "TOKEN"), ncfg(n, "RPS"), ncfg(n, "DOWN")))
    sys.stderr.write("[mock] listening on :%d  (chaos=%s)\n"
                     % (port, "off" if gcfg("DISABLE_CHAOS") == "1" else "on"))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
