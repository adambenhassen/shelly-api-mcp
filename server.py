"""Shelly MCP — a small read-only MCP server that wraps the Shelly **Cloud**
Control API as curated, well-described tools for the Hermes agent.

There is no official MCP for reading your own Shelly device data: the only
official Shelly MCP (shelly-api-docs.mcp.shelly.link) is documentation-only and
never touches your account. The community MCPs are either DeskAgent-only plugins
(game4automation/shelly) or control-focused with no real consumption tooling
(mslavov/shelly-mcp). So this sidecar talks to the Shelly Cloud Control API
directly — the same cloud your devices report to — exposing read-only electricity
*consumption* tools.

Endpoints used:
  POST (auth_key in the body):
    - /interface/device/list  -> device inventory (id, name, model, gen, online)
    - /device/all_status      -> status of every device in one call
    - /device/status?id=<id>  -> status of a single device
  GET (auth_key as a query param):
    - /v2/statistics/{power-consumption,net-energy}/em-3p -> historical buckets
The Cloud Control API is rate-limited (~1 req/s per Shelly's docs — not enforced
here); the brief response cache (CACHE_TTL) is the only client-side mitigation.

Parsing is generic across device families:
  - Gen2 energy meters:  em:N (live, total_act_power) + emdata:N (cumulative Wh)
  - Gen2 switches/plugs: switch:N / pm1:N (apower + aenergy.total)
  - Gen1 (best effort):  meters[] / emeters[]
Energy counters are Wh on the wire; reported here in kWh.

Streamable HTTP at /mcp (FastMCP default). Read-only: no control endpoints wrapped.
"""

import datetime
import functools
import json
import os
import time

import httpx
from mcp.server.fastmcp import FastMCP

def _require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing required environment variable {name!r}")
    return val


@functools.lru_cache(maxsize=1)
def _creds() -> tuple[str, str]:
    """(base_url, auth_key) from the environment, validated. Read lazily and cached so
    importing this module never requires the env to be set — only making a request does."""
    server = _require_env("SHELLY_SERVER").rstrip("/")
    if not server.startswith("http"):
        server = _DEFAULT_SCHEME + server
    return server, _require_env("SHELLY_AUTH_KEY")


TIMEOUT = float(os.environ.get("SHELLY_TIMEOUT", "20"))
CACHE_TTL = float(os.environ.get("SHELLY_CACHE_TTL", "5"))
PORT = int(os.environ.get("MCP_PORT", "3000"))

WH_PER_KWH = 1000.0  # energy counters arrive in Wh on the wire; surfaced in kWh
_KWH_DP = 3          # decimal places for kWh values
_COST_DP = 4         # decimal places for tariff cost
_DEFAULT_SCHEME = "https://"  # assumed when SHELLY_SERVER is given as a bare host

class _TTLCache:
    """Tiny time-bounded cache for read-only Cloud responses. `get` returns None on a
    miss or expiry; callers only ever store truthy payloads, so None is unambiguous."""

    def __init__(self, ttl: float):
        self._ttl = ttl
        self._store: dict[str, tuple[float, object]] = {}

    def get(self, key: str):
        hit = self._store.get(key)
        if hit and time.time() - hit[0] < self._ttl:
            return hit[1]
        return None

    def set(self, key: str, value) -> None:
        self._store[key] = (time.time(), value)

    def clear(self) -> None:
        self._store.clear()


mcp = FastMCP("shelly", host="0.0.0.0", port=PORT)
_client = httpx.Client(timeout=TIMEOUT)
_cache = _TTLCache(CACHE_TTL)


def _send(method: str, url: str, **kw) -> dict:
    """HTTP request with errors classified into actionable messages."""
    try:
        r = _client.request(method, url, **kw)
    except httpx.RequestError as e:
        raise RuntimeError(f"Could not reach Shelly Cloud: {e}") from e
    if not r.is_success:
        code = r.status_code
        if code in (401, 403):
            raise RuntimeError(f"Shelly Cloud auth failed (HTTP {code}) — check SHELLY_AUTH_KEY")
        if code == 429:
            raise RuntimeError("Shelly Cloud rate-limited (HTTP 429) — retry shortly")
        raise RuntimeError(f"Shelly Cloud HTTP {code}: {r.text[:200]}")
    return r.json()


def _post(path: str, **data) -> dict:
    """Cached HTTPS POST to the Cloud Control API (auth_key injected)."""
    key = f"{path}:{sorted(data.items())}"
    hit = _cache.get(key)
    if hit is not None:
        return hit
    server, auth = _creds()
    body = _send("POST", f"{server}/{path.lstrip('/')}", data={**data, "auth_key": auth})
    if not body.get("isok", False):
        raise RuntimeError(f"Shelly Cloud error: {body.get('errors') or body}")
    result = body["data"]
    if result:  # don't pin a transient empty response for the whole TTL
        _cache.set(key, result)
    return result


def _to_json(data) -> str:
    """Serialize a payload to a pretty JSON string (the tools' return type)."""
    return json.dumps(data, indent=2, default=str)


def _err(message: str, error_type: str) -> dict:
    """A structured error value: message + a machine-readable error_type, kept uniform
    across the exception boundary, request validation, and the not-reporting marker."""
    return {"error": message, "error_type": error_type}


def _error(e: Exception) -> dict:
    """Tool-boundary error from an exception — error_type is the exception class so the
    agent can tell a classified cloud failure (RuntimeError from _send) from an internal
    bug (KeyError/TypeError on schema drift)."""
    return _err(str(e), type(e).__name__)


def _devices() -> dict:
    """{id: meta} from /interface/device/list (names, model, gen, online)."""
    return _post("interface/device/list").get("devices", {})


def _all_status() -> dict:
    """{id: device_status} from /device/all_status."""
    return _post("device/all_status").get("devices_status", {})


def _resolve(device_id: str | None) -> list[str]:
    """Device ids to operate on: the given one, or the full account inventory.
    Resolved from the device *list* (not the status payload) so offline/not-reporting
    devices are still enumerated and get an explicit marker rather than silently
    vanishing. Sorted — the cloud's dict order isn't guaranteed."""
    if device_id:
        return [device_id]
    return sorted(_devices().keys())


def _num(val, warnings: list | None = None, label: str = "") -> float | None:
    """Coerce to float, keeping 'missing/null/unparseable' distinct from a real value.
    Returns None (and, when `warnings` is given, records why) for the former so callers
    never sum absent data as 0. Pass no `warnings` for genuinely-optional fields."""
    if val is None:
        if warnings is not None:
            warnings.append(f"{label}: missing")
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        if warnings is not None:
            warnings.append(f"{label}: not numeric ({val!r})")
        return None


def _kwh(wh, warnings: list | None = None, label: str = "") -> float | None:
    """Wh -> kWh, rounded. None for missing/bad input (see _num), not a fake 0."""
    n = _num(wh, warnings, label)
    return None if n is None else round(n / WH_PER_KWH, _KWH_DP)


def _live_em(comp: str, val: dict, warnings: list) -> tuple[float, dict]:
    """Live power for a gen2 em:N 3-phase meter. Returns (watts, section_updates) — the
    updates name the out sections to merge into. Phase voltage/current/pf/apparent-power/
    frequency pass through raw (display only); the device's total_act_power is the
    authoritative total, keyed per component so a second em:N can't overwrite the first."""
    phases = {
        ph: {
            "act_power_w": val.get(f"{ph}_act_power"),
            "aprt_power_va": val.get(f"{ph}_aprt_power"),
            "voltage_v": val.get(f"{ph}_voltage"),
            "current_a": val.get(f"{ph}_current"),
            "pf": val.get(f"{ph}_pf"),
            "freq_hz": val.get(f"{ph}_freq"),
        }
        for ph in ("a", "b", "c")
    }
    total = _num(val.get("total_act_power"), warnings, f"{comp}.total_act_power") or 0.0
    return total, {
        "phases": {comp: phases},
        "aprt_power_va": {comp: val.get("total_aprt_power")},
        "current_a": {comp: val.get("total_current")},
        "neutral_current_a": {comp: val.get("n_current")},
    }


def _live_channel(comp: str, val: dict, warnings: list) -> tuple[float, dict]:
    """Live power for a gen2 switch:N / pm1:N channel. Returns (watts, section_updates)."""
    p = _num(val.get("apower"), warnings, f"{comp}.apower")
    return (p or 0.0), {"channels": {comp: {
        "act_power_w": None if p is None else round(p, 2),
        "voltage_v": val.get("voltage"),
        "current_a": val.get("current"),
    }}}


def _live_gen1(comp: str, meters: list, warnings: list) -> tuple[float, dict]:
    """Live power for gen1 meters[]/emeters[] (best effort). Returns (watts, updates)."""
    total = 0.0
    channels = {}
    for i, m in enumerate(meters):
        p = _num(m.get("power"), warnings, f"{comp}:{i}.power")
        channels[f"{comp}:{i}"] = None if p is None else round(p, 2)
        total += p or 0.0
    return total, {"channels": channels}


def _component_errors(status: dict) -> list:
    """Fault flags a component reports in its `errors` array (e.g. em:0
    power_meter_failure, phase_sequence, no_load) — surfaced so a meter fault isn't
    silently ignored. Keyed by component so the agent can tell which one is at fault."""
    return [f"{comp}: {err}"
            for comp, val in status.items() if isinstance(val, dict)
            for err in (val.get("errors") or [])]


def _live_power(status: dict) -> dict:
    """Extract current active power (W) from a device_status, across families.
    Missing/null power readings are reported in `warnings` (and set `partial`)
    rather than silently counted as 0, so the total is never quietly too low.
    Device-reported component faults (`errors`) are surfaced the same way."""
    out: dict = {"total_act_power_w": 0.0, "phases": {}, "channels": {}}
    warnings: list = _component_errors(status)
    total = 0.0
    for comp, val in status.items():
        if isinstance(val, list) and comp in ("meters", "emeters"):
            inc, updates = _live_gen1(comp, val, warnings)
        elif isinstance(val, dict) and comp.startswith("em:"):
            inc, updates = _live_em(comp, val, warnings)
        elif isinstance(val, dict) and comp.startswith(("switch:", "pm1:")):
            inc, updates = _live_channel(comp, val, warnings)
        else:
            continue
        total += inc
        for section, entries in updates.items():
            out.setdefault(section, {}).update(entries)
    out["total_act_power_w"] = round(total, 2)
    if warnings:
        out["warnings"], out["partial"] = warnings, True
    return out


def _cum_emdata(comp: str, val: dict, warnings: list) -> tuple[float, float, dict]:
    """Lifetime energy for a gen2 emdata:N 3-phase meter. Returns (consumed, returned,
    detail) kWh, detail keyed by component. Consumed is warned-on-missing; returned/
    per-phase stay best-effort."""
    c = _kwh(val.get("total_act"), warnings, f"{comp}.total_act")
    ret = _kwh(val.get("total_act_ret"))
    detail = {
        "consumed_kwh": c,
        "returned_kwh": ret,
        "phases_consumed_kwh": {ph: _kwh(val.get(f"{ph}_total_act_energy")) for ph in ("a", "b", "c")},
        "phases_returned_kwh": {ph: _kwh(val.get(f"{ph}_total_act_ret_energy")) for ph in ("a", "b", "c")},
    }
    return c or 0.0, ret or 0.0, {comp: detail}


def _cum_channel(comp: str, val: dict, warnings: list) -> tuple[float, float, dict]:
    """Lifetime energy for a gen2 switch:N / pm1:N channel. Returns (consumed, returned,
    detail) kWh, detail keyed by component for the caller to merge."""
    ae = val.get("aenergy") or {}
    kwh = _kwh(ae.get("total"), warnings, f"{comp}.aenergy.total")
    ret = _kwh((val.get("ret_aenergy") or {}).get("total"))
    return kwh or 0.0, ret or 0.0, {comp: {"consumed_kwh": kwh, "returned_kwh": ret}}


def _cum_gen1(comp: str, meters: list, warnings: list) -> tuple[float, float, dict]:
    """Lifetime energy for gen1 emeters[]. `meters[]` are skipped: their 'total' is
    Watt-minutes, not Wh, so summing them would be a 60x error. Returns (consumed,
    returned=0, detail) — gen1 emeters expose no export counter."""
    consumed = 0.0
    detail = {}
    if comp == "emeters":
        for i, m in enumerate(meters):
            kwh = _kwh(m.get("total"), warnings, f"{comp}:{i}.total")
            detail[f"{comp}:{i}"] = {"consumed_kwh": kwh}
            consumed += kwh or 0.0
    return consumed, 0.0, detail


def _cumulative_energy(status: dict) -> dict:
    """Extract lifetime energy counters (kWh) from a device_status. A missing/null
    *consumption* counter is reported in `warnings` (and sets `partial`) instead of
    being summed as 0; returned/export and per-phase fields stay best-effort (None
    when absent, no warning) since many devices legitimately don't report them."""
    out: dict = {"total_consumed_kwh": 0.0, "total_returned_kwh": 0.0, "detail": {}}
    warnings: list = []
    consumed = returned = 0.0
    for comp, val in status.items():
        if isinstance(val, list) and comp in ("meters", "emeters"):
            c, ret, detail = _cum_gen1(comp, val, warnings)
        elif isinstance(val, dict) and comp.startswith("emdata:"):
            c, ret, detail = _cum_emdata(comp, val, warnings)
        elif isinstance(val, dict) and comp.startswith(("switch:", "pm1:")):
            c, ret, detail = _cum_channel(comp, val, warnings)
        else:
            continue
        consumed, returned = consumed + c, returned + ret
        out["detail"].update(detail)
    out["total_consumed_kwh"] = round(consumed, _KWH_DP)
    out["total_returned_kwh"] = round(returned, _KWH_DP)
    if warnings:
        out["warnings"], out["partial"] = warnings, True
    return out


def _temp(status: dict) -> float | None:
    """Meter temperature (°C) from the first temperature:N component, or None."""
    for comp, val in status.items():
        if comp.startswith("temperature:") and isinstance(val, dict):
            return val.get("tC")
    return None


def _stats(path: str, **params) -> dict:
    """GET a Shelly Cloud /v2/statistics/* endpoint (auth_key as query param —
    the stable Control-API key works here, no per-session JWT needed). Unlike the
    POST control API this returns its payload directly, with no isok/data envelope."""
    server, auth = _creds()
    params["auth_key"] = auth
    return _send("GET", f"{server}/{path.lstrip('/')}", params=params)


def _status_for(allst: dict, did: str) -> dict | None:
    """device_status for an id, or None if the device isn't in the status payload
    (unknown id / offline / not reporting) — so callers can flag it instead of
    fabricating an all-zeros reading."""
    entry = allst.get(did)
    if isinstance(entry, dict):
        return entry.get("device_status") or entry
    return None


# Default date_from ("YYYY-MM-DD HH:MM:SS") for a named range — the start of the
# current day/week/month/year in the *process* local time (naive datetime.now()).
# The cloud interprets it in the device timezone, so the deployment must run in that
# timezone; the Dockerfile pins TZ=Europe/Ljubljana (this account's Shelly Pro 3EM).
def _default_from(date_range: str) -> str:
    now = datetime.datetime.now()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if date_range == "week":
        d = midnight - datetime.timedelta(days=now.weekday())
    elif date_range == "month":
        d = midnight.replace(day=1)
    elif date_range == "year":
        d = midnight.replace(month=1, day=1)
    else:  # day / custom fallback
        d = midnight
    return d.strftime("%Y-%m-%d %H:%M:%S")


@mcp.tool()
def list_devices() -> str:
    """List the Shelly devices in this Cloud account with their id, friendly name,
    model code, generation, mode, online state and local IP. Use the returned id
    with the other tools (or omit it to act on all devices)."""
    try:
        devs = _devices()
        out = [
            {
                "id": d.get("id", did),
                "name": d.get("name"),
                "model": d.get("type"),
                "category": d.get("category"),
                "gen": d.get("gen"),
                "mode": d.get("mode"),
                "online": d.get("cloud_online"),
                "ip": d.get("ip"),
            }
            for did, d in devs.items()
        ]
        return _to_json(out)
    except Exception as e:  # noqa: BLE001 — surface to the agent, don't crash
        return _to_json(_error(e))


def _per_device(device_id: str | None, parse) -> dict:
    """Run a status `parse` callback over the resolved device(s), marking any that
    aren't reporting. Shared by get_power, get_energy, and get_consumption_summary
    (which passes a callback that merges both parsers, then joins device metadata)."""
    allst = _all_status()
    result = {}
    for did in _resolve(device_id):
        st = _status_for(allst, did)
        result[did] = _err("device not found or not reporting", "not_reporting") if st is None else parse(st)
    return result


@mcp.tool()
def get_power(device_id: str | None = None) -> str:
    """Current ELECTRICITY DRAW right now, in watts. Returns total active power plus
    a per-phase (a/b/c) breakdown for 3-phase meters, or per-channel for plugs/switches,
    including voltage, current and power factor. Pass a device_id to target one device,
    or omit it to cover all devices. This is the live 'how much am I using now' reading."""
    try:
        return _to_json(_per_device(device_id, _live_power))
    except Exception as e:  # noqa: BLE001
        return _to_json(_error(e))


@mcp.tool()
def get_energy(device_id: str | None = None) -> str:
    """Cumulative (lifetime) ENERGY CONSUMPTION counters in kWh: total consumed,
    total returned/exported to grid, plus per-phase consumed totals (under each
    meter's `detail`) for 3-phase meters. Pass a device_id to target one device,
    or omit it to cover all. These are monotonic
    counters — sample twice over an interval and subtract to get consumption in that
    window."""
    try:
        return _to_json(_per_device(device_id, _cumulative_energy))
    except Exception as e:  # noqa: BLE001
        return _to_json(_error(e))


def _row_wh(r: dict):
    """A history row's Wh value: `consumption` for power-consumption, `active_net`
    for net-energy. None when neither is present (so callers never fake a 0)."""
    return r.get("consumption", r.get("active_net"))


def _history_device(device_id: str | None) -> tuple[str | None, str | None]:
    """Resolve the single target device for a range query. Returns (id, None) or,
    when ambiguous/absent, (None, error_message). Multiple devices need an explicit id."""
    if device_id:
        return device_id, None
    ids = _resolve(None)
    if not ids:
        return None, "no device found"
    if len(ids) > 1:
        return None, f"multiple devices; specify device_id (one of {ids})"
    return ids[0], None


def _merge_history(history: list) -> tuple[list, int, int]:
    """Combine per-channel `history` groups into one row per datetime, used when the
    endpoint's pre-combined `sum` is absent. Returns (rows, gaps, partial_buckets): a
    datetime no channel reported is a gap; one only some channels reported is partial.
    A missing/value-less channel row is never folded in as a fake 0."""
    merged: dict[str, dict] = {}
    seen: set = set()
    missing_at: set = set()
    for group in history:
        for r in group:
            seen.add(r["datetime"])
            val = _row_wh(r)
            if r.get("missing") or val is None:  # non-reporting channel for this bucket
                missing_at.add(r["datetime"])
                continue
            m = merged.setdefault(r["datetime"], {"consumption": 0, "cost": 0, "reversed": 0})
            m["consumption"] += val or 0
            m["cost"] += r.get("cost", 0) or 0
            m["reversed"] += r.get("reversed", 0) or 0
    rows = [{"datetime": k, **v} for k, v in sorted(merged.items())]
    return rows, len(seen - merged.keys()), len(missing_at & merged.keys())


def _history_buckets(rows: list, is_consumption: bool,
                     gaps: int, partial_buckets: int) -> tuple[list, dict, int, int]:
    """Build the per-bucket kWh series + range totals from `rows`, carrying the gap and
    partial-bucket counts forward. A meter-flagged bucket is a gap; a present bucket
    with no metric value is partial — neither is summed as a fake 0."""
    buckets, t_kwh, t_cost, t_ret = [], 0.0, 0.0, 0.0
    for r in rows:
        if r.get("missing"):  # meter-flagged whole-bucket gap
            gaps += 1
            continue
        raw = _row_wh(r)
        if raw is None:  # present bucket but no metric value — flag, don't fake a 0
            partial_buckets += 1
            continue
        wh = raw or 0  # a genuine 0 stays 0
        bucket = {"datetime": r.get("datetime"), "consumption_kwh": round(wh / WH_PER_KWH, _KWH_DP)}
        t_kwh += wh
        if is_consumption:  # cost/exported only meaningful for the consumption metric
            cost, ret = r.get("cost", 0) or 0, r.get("reversed", 0) or 0
            bucket["cost"] = round(cost, _COST_DP)
            bucket["exported_kwh"] = round(ret / WH_PER_KWH, _KWH_DP)
            t_cost += cost
            t_ret += ret
        buckets.append(bucket)
    totals = {"consumption_kwh": round(t_kwh / WH_PER_KWH, _KWH_DP)}
    if is_consumption:
        totals["cost"] = round(t_cost, _COST_DP)
        totals["exported_kwh"] = round(t_ret / WH_PER_KWH, _KWH_DP)
    return buckets, totals, gaps, partial_buckets


def _stats_error(data) -> str | None:
    """An error message when a 200-OK stats body signals failure, else None. The v2
    endpoint usually signals failure via HTTP status (handled in _send), but a 200-OK
    error body must be surfaced rather than masked by the generic 'no statistics' path."""
    if isinstance(data, dict) and (data.get("isok") is False or data.get("error") or data.get("errors")):
        return f"Shelly statistics error: {data.get('errors') or data.get('error') or data}"
    return None


def _history_rows(data: dict) -> tuple[list, int, int, str]:
    """(rows, gaps, partial_buckets, source) from a stats payload — prefer the
    pre-combined `sum`, fall back to merging per-channel `history`."""
    rows = data.get("sum")
    if rows:
        return rows, 0, 0, "sum"
    rows, gaps, partial = _merge_history(data.get("history", []))
    return rows, gaps, partial, "history-merge"


def _flag_partial(out: dict, gaps: int, partial_buckets: int) -> dict:
    """Annotate the response with gap/partial counts so an incomplete range is never
    presented as whole. Totals cover only the reported buckets."""
    if gaps:
        out["gaps"] = gaps
    if partial_buckets:
        out["partial_buckets"] = partial_buckets
    if gaps or partial_buckets:
        out["partial"] = True
    return out


def _history(stat: str, device_id: str | None, date_range: str,
             date_from: str | None, date_to: str | None) -> str:
    """Shared time-series fetch for the /v2/statistics/{stat}/em-3p endpoints
    (stat = 'power-consumption' or 'net-energy'). Sums across phases via the
    endpoint's combined `sum` field (falling back to merging the per-channel
    `history` groups when `sum` is absent); converts Wh→kWh and totals the range."""
    did, err = _history_device(device_id)
    if err:
        return _to_json(_err(err, "validation"))
    if date_range == "custom" and not (date_from and date_to):
        return _to_json(_err("custom range requires both date_from and date_to", "validation"))

    params = {
        "id": did,
        "channel": 0,  # endpoint returns all 3 phases regardless; we use the combined `sum`
        "date_range": date_range,
        "date_from": date_from or _default_from(date_range),
        "period": 5,
    }
    if date_to:
        params["date_to"] = date_to

    # em-3p = 3-phase energy meter (this account's Shelly Pro 3EM). Other device
    # families use a different path segment (em-1p / switch), not needed here.
    data = _stats(f"v2/statistics/{stat}/em-3p", **params)
    err = _stats_error(data)
    if err:
        return _to_json({**_err(err, "cloud_error"), "device_id": did, "metric": stat})

    rows, gaps, partial_buckets, source = _history_rows(data)
    # An empty result means the fetch returned no series at all (bad range, device
    # with no em-3p data) — surface it instead of silently reporting "0 kWh", which
    # is indistinguishable from a real zero.
    if not rows:
        return _to_json({**_err("no statistics returned for this range", "no_data"),
                      "device_id": did, "metric": stat, "date_from": params["date_from"]})

    buckets, totals, gaps, partial_buckets = _history_buckets(
        rows, stat == "power-consumption", gaps, partial_buckets)
    out = {
        "device_id": did,
        "metric": stat,
        "timezone": data.get("timezone"),
        "interval": data.get("interval"),
        "date_range": date_range,
        "date_from": params["date_from"],
        "date_to": params.get("date_to"),
        "source": source,
        "buckets": buckets,
        "totals": totals,
    }
    return _to_json(_flag_partial(out, gaps, partial_buckets))


@mcp.tool()
def get_consumption_history(
    device_id: str | None = None,
    date_range: str = "day",
    date_from: str | None = None,
    date_to: str | None = None,
) -> str:
    """HISTORICAL electricity consumption over time, with cost — the 'how much did I
    use yesterday / this week / last month' tool. Returns a time series of buckets
    (hourly for a day, daily for week/month, monthly for year) with grid-drawn kWh,
    cost (in the account's tariff currency — EUR for this account), and grid-exported
    kWh, summed across all phases, plus totals for the range. This is GRID CONSUMPTION
    (energy drawn from the grid). Only 3-phase energy meters (em-3p, e.g. Shelly Pro
    3EM) are supported; other device families return an error.

    Args:
      device_id: which 3-phase meter (omit only if the account has exactly one device;
                 with several you must pass an id).
      date_range: 'day' | 'week' | 'month' | 'year' | 'custom'.
      date_from:  start as 'YYYY-MM-DD HH:MM:SS' (local). Omit to default to the start
                  of the current day/week/month/year. REQUIRED for 'custom'.
      date_to:    end as 'YYYY-MM-DD HH:MM:SS' (local). Only for 'custom'.
    """
    try:
        return _history("power-consumption", device_id, date_range, date_from, date_to)
    except Exception as e:  # noqa: BLE001
        return _to_json(_error(e))


@mcp.tool()
def get_net_energy_history(
    device_id: str | None = None,
    date_range: str = "day",
    date_from: str | None = None,
    date_to: str | None = None,
) -> str:
    """HISTORICAL NET energy over time — the grid balance (energy imported minus energy
    exported back to the grid) per bucket. `consumption_kwh` is signed: positive = net
    import, negative = net export. Same args/shape as get_consumption_history, but this
    metric carries NO cost or exported fields (the sign already encodes export). For a
    site WITHOUT solar/export this equals grid consumption; for a prosumer it shows the
    net position. Use get_consumption_history for pure grid draw, this for net balance.
    3-phase meters (em-3p) only.

    Args:
      device_id, date_range, date_from, date_to — see get_consumption_history.
    """
    try:
        return _history("net-energy", device_id, date_range, date_from, date_to)
    except Exception as e:  # noqa: BLE001
        return _to_json(_error(e))


def _summary_entry(st: dict) -> dict:
    """Per-device summary fields from a device_status: live power, lifetime energy,
    meter temperature. Merges partial/warnings from both parsers so a falsely-low
    reading is never hidden. Device metadata (name/model/online) is joined by the tool."""
    power = _live_power(st)
    energy = _cumulative_energy(st)
    entry = {
        "now_power_w": power["total_act_power_w"],
        "now_phases": power.get("phases") or power.get("channels"),
        "lifetime_consumed_kwh": energy["total_consumed_kwh"],
        "lifetime_returned_kwh": energy["total_returned_kwh"],
        "meter_temp_c": _temp(st),
        "ts": st.get("ts"),
    }
    if power.get("partial") or energy.get("partial"):
        entry["partial"] = True
        entry["warnings"] = power.get("warnings", []) + energy.get("warnings", [])
    return entry


@mcp.tool()
def get_consumption_summary(device_id: str | None = None) -> str:
    """One-shot human-friendly electricity summary per device: friendly name + model,
    current total draw (W) with per-phase detail, lifetime consumed/returned energy
    (kWh), and meter temperature. Best single call to answer 'what's my electricity
    consumption?'. Omit device_id for all devices."""
    try:
        devs = _devices()
        result = _per_device(device_id, _summary_entry)  # shared resolve + not-reporting marker
        for did, entry in result.items():  # join device metadata by id
            meta = devs.get(did, {})
            entry["name"] = meta.get("name")
            entry["online"] = meta.get("cloud_online")
            if "error" not in entry:
                entry["model"] = meta.get("type")
        return _to_json(result)
    except Exception as e:  # noqa: BLE001
        return _to_json(_error(e))


@mcp.tool()
def get_device_status(device_id: str) -> str:
    """Raw, complete device_status JSON for one device (every component as reported by
    Shelly Cloud). Escape hatch for fields the curated tools don't surface. Get the
    device_id from list_devices(). Unlike the other tools, device_id is REQUIRED here:
    a full raw dump is a single-device escape hatch, not an all-devices operation."""
    try:
        data = _post("device/status", id=device_id)
        return _to_json(data.get("device_status", data))
    except Exception as e:  # noqa: BLE001
        return _to_json(_error(e))


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
