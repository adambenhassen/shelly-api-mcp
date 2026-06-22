"""Unit tests for the pure parsing helpers in server.py (no network).

These guard the cross-device parsing and the 'missing data is never summed as a
fake 0' invariant — exactly the schema-drift regressions the review flagged.
"""

import datetime
import json
import os

import httpx
import pytest

_FAKE_SERVER = "https://example.invalid"  # never contacted; tests mock the transport
_FAKE_URL = "http://x"                    # placeholder URL for _send transport tests

os.environ.setdefault("SHELLY_SERVER", _FAKE_SERVER)
os.environ.setdefault("SHELLY_AUTH_KEY", "test-key")

import server  # noqa: E402


# --- _num / _kwh: missing vs zero -------------------------------------------

def test_num_distinguishes_missing_from_zero():
    w: list = []
    assert server._num(0, w, "x") == 0.0   # genuine zero stays a value
    assert server._num(None, w, "x") is None
    assert server._num("nope", w, "x") is None
    assert len(w) == 2  # the None and the unparseable both recorded


def test_num_optional_is_silent():
    assert server._num(None) is None  # no warnings list => best-effort, no record


def test_kwh_converts_and_guards():
    assert server._kwh(1500) == 1.5
    assert server._kwh(None) is None
    assert server._kwh("x") is None


# --- _live_power -------------------------------------------------------------

def test_live_power_gen2_three_phase():
    st = {"em:0": {"a_act_power": 100, "b_act_power": 200, "c_act_power": 50,
                   "total_act_power": 350, "total_current": 1.5}}
    out = server._live_power(st)
    assert out["total_act_power_w"] == 350.0
    assert out["phases"]["em:0"]["a"]["act_power_w"] == 100
    assert "partial" not in out


def test_live_em_exposes_per_phase_apparent_power_and_freq():
    st = {"em:0": {"a_act_power": 107.6, "a_voltage": 236.9, "a_current": 0.54,
                   "a_pf": 0.84, "a_aprt_power": 128.4, "a_freq": 50,
                   "total_act_power": 227.96}}
    a = server._live_power(st)["phases"]["em:0"]["a"]
    assert a["aprt_power_va"] == 128.4
    assert a["freq_hz"] == 50


def test_live_power_surfaces_component_errors():
    # the device reports a meter fault in its `errors` array — it must not be ignored
    st = {"em:0": {"total_act_power": 100, "errors": ["power_meter_failure"]}}
    out = server._live_power(st)
    assert out["partial"] is True
    assert any("power_meter_failure" in w for w in out["warnings"])


def test_live_power_empty_errors_is_not_partial():
    st = {"em:0": {"total_act_power": 100, "errors": []}}
    assert "partial" not in server._live_power(st)


def test_live_em_exposes_neutral_current():
    st = {"em:0": {"total_act_power": 100, "n_current": 0.12}}
    out = server._live_power(st)
    assert out["neutral_current_a"]["em:0"] == 0.12


def test_live_power_switch_channel():
    st = {"switch:0": {"apower": 42.5, "voltage": 230, "current": 0.18}}
    out = server._live_power(st)
    assert out["total_act_power_w"] == 42.5
    assert out["channels"]["switch:0"]["act_power_w"] == 42.5


def test_live_power_gen1_meters_list():
    st = {"meters": [{"power": 10}, {"power": 5}]}
    out = server._live_power(st)
    assert out["total_act_power_w"] == 15.0
    assert out["channels"]["meters:0"] == 10.0


def test_live_power_missing_power_flags_partial_not_zero():
    st = {"switch:0": {"apower": None, "voltage": 230}}
    out = server._live_power(st)
    assert out["partial"] is True
    assert out["channels"]["switch:0"]["act_power_w"] is None
    assert out["total_act_power_w"] == 0.0  # not counted, and flagged
    assert out["warnings"]


def test_live_power_genuine_zero_is_not_partial():
    st = {"switch:0": {"apower": 0}}
    out = server._live_power(st)
    assert out["total_act_power_w"] == 0.0
    assert "partial" not in out


def test_live_power_multi_em_not_overwritten():
    st = {"em:0": {"total_act_power": 100}, "em:1": {"total_act_power": 200}}
    out = server._live_power(st)
    assert out["total_act_power_w"] == 300.0
    assert set(out["phases"]) == {"em:0", "em:1"}  # both kept, neither clobbered


# --- _cumulative_energy ------------------------------------------------------

def test_cumulative_emdata():
    st = {"emdata:0": {"total_act": 5000, "total_act_ret": 1000,
                       "a_total_act_energy": 2000}}
    out = server._cumulative_energy(st)
    assert out["total_consumed_kwh"] == 5.0
    assert out["total_returned_kwh"] == 1.0
    assert out["detail"]["emdata:0"]["phases_consumed_kwh"]["a"] == 2.0


def test_cumulative_emdata_exposes_per_phase_returned():
    st = {"emdata:0": {"total_act": 5000, "total_act_ret": 0,
                       "a_total_act_ret_energy": 0, "b_total_act_ret_energy": 1500}}
    detail = server._cumulative_energy(st)["detail"]["emdata:0"]
    assert detail["phases_returned_kwh"]["a"] == 0.0  # genuine 0 stays 0
    assert detail["phases_returned_kwh"]["b"] == 1.5
    assert detail["phases_returned_kwh"]["c"] is None  # absent phase, not a fake 0


def test_cumulative_switch_aenergy():
    st = {"switch:0": {"aenergy": {"total": 2500}}}
    out = server._cumulative_energy(st)
    assert out["total_consumed_kwh"] == 2.5


def test_cumulative_gen1_emeter_only():
    st = {"emeters": [{"total": 1000}], "meters": [{"total": 999}]}
    out = server._cumulative_energy(st)
    assert out["total_consumed_kwh"] == 1.0  # meters excluded (Watt-minute units)


def test_cumulative_missing_consumed_flags_partial():
    st = {"emdata:0": {"total_act": None}}
    out = server._cumulative_energy(st)
    assert out["partial"] is True
    assert out["detail"]["emdata:0"]["consumed_kwh"] is None


def test_cumulative_missing_return_is_best_effort():
    st = {"switch:0": {"aenergy": {"total": 1000}}}  # no ret_aenergy
    out = server._cumulative_energy(st)
    assert "partial" not in out  # absent return must NOT flag partial
    assert out["detail"]["switch:0"]["returned_kwh"] is None


# --- _status_for -------------------------------------------------------------

def test_status_for_shapes_and_missing():
    allst = {"a": {"device_status": {"x": 1}}, "b": {"y": 2}}
    assert server._status_for(allst, "a") == {"x": 1}
    assert server._status_for(allst, "b") == {"y": 2}
    assert server._status_for(allst, "missing") is None


# --- _default_from -----------------------------------------------------------

def test_default_from_ranges():
    assert server._default_from("day").endswith("00:00:00")
    assert server._default_from("month")[8:10] == "01"
    assert server._default_from("year")[5:10] == "01-01"


# --- _send: error classification (mocked transport) --------------------------

class _FakeResp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self.is_success = 200 <= status < 300
        self.text = text
        self._payload = payload

    def json(self):
        return self._payload


@pytest.mark.parametrize("status, needle", [
    (401, "auth failed"),
    (403, "auth failed"),
    (429, "rate-limited"),
    (500, "HTTP 500"),
])
def test_send_http_errors_classified(monkeypatch, status, needle):
    monkeypatch.setattr(server._client, "request",
                        lambda *a, **k: _FakeResp(status, text="body"))
    with pytest.raises(RuntimeError, match=needle):
        server._send("GET", _FAKE_URL)


def test_send_network_error_classified(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(server._client, "request", boom)
    with pytest.raises(RuntimeError, match="Could not reach"):
        server._send("GET", _FAKE_URL)


def test_send_success_returns_json(monkeypatch):
    monkeypatch.setattr(server._client, "request",
                        lambda *a, **k: _FakeResp(200, payload={"ok": 1}))
    assert server._send("GET", _FAKE_URL) == {"ok": 1}


# --- _history: time-series aggregation (mocked _stats) -----------------------

def _patch_stats(monkeypatch, payload):
    monkeypatch.setattr(server, "_stats", lambda path, **p: payload)


def test_history_consumption_sum_path(monkeypatch):
    _patch_stats(monkeypatch, {
        "timezone": "Europe/Ljubljana", "interval": "hour",
        "sum": [
            {"datetime": "2026-06-22 00:00:00", "consumption": 271, "cost": 0.05, "reversed": 0},
            {"datetime": "2026-06-22 01:00:00", "consumption": 500, "cost": 0.10, "reversed": 100},
        ],
    })
    out = json.loads(server._history("power-consumption", "dev1", "day", None, None))
    assert out["source"] == "sum"
    assert out["totals"] == {"consumption_kwh": 0.771, "cost": 0.15, "exported_kwh": 0.1}
    assert out["buckets"][0] == {"datetime": "2026-06-22 00:00:00",
                                 "consumption_kwh": 0.271, "cost": 0.05, "exported_kwh": 0.0}
    assert "partial" not in out


def test_history_net_energy_omits_cost_and_export(monkeypatch):
    _patch_stats(monkeypatch, {"sum": [
        {"datetime": "a", "active_net": 627},
        {"datetime": "b", "active_net": -200},  # signed: negative = net export
    ]})
    out = json.loads(server._history("net-energy", "dev1", "day", None, None))
    assert out["totals"] == {"consumption_kwh": 0.427}  # no cost / exported keys
    assert out["buckets"][1]["consumption_kwh"] == -0.2
    assert "cost" not in out["buckets"][0]
    assert "exported_kwh" not in out["buckets"][0]


def test_history_counts_gaps_not_drops_them_silently(monkeypatch):
    _patch_stats(monkeypatch, {"sum": [
        {"datetime": "a", "consumption": 100},
        {"datetime": "b", "missing": True},
    ]})
    out = json.loads(server._history("power-consumption", "dev1", "day", None, None))
    assert out["gaps"] == 1
    assert out["partial"] is True
    assert len(out["buckets"]) == 1


def test_history_sum_bucket_missing_value_flags_partial(monkeypatch):
    # a present (non-missing) bucket with no metric field must not become a fake 0
    _patch_stats(monkeypatch, {"sum": [
        {"datetime": "a", "consumption": 200},
        {"datetime": "b"},  # no consumption/active_net, not flagged missing
    ]})
    out = json.loads(server._history("power-consumption", "dev1", "day", None, None))
    assert out["partial_buckets"] == 1 and out["partial"] is True
    assert len(out["buckets"]) == 1  # "b" is not emitted as a 0 bucket
    assert out["totals"]["consumption_kwh"] == 0.2  # "b" added nothing


def test_history_merge_valueless_channel_treated_as_missing(monkeypatch):
    # a channel row with neither `missing` nor a metric value is a non-reporting channel
    _patch_stats(monkeypatch, {"history": [
        [{"datetime": "a"}],                        # no value, no missing flag
        [{"datetime": "a", "consumption": 50}],     # another channel did report
    ]})
    out = json.loads(server._history("power-consumption", "dev1", "day", None, None))
    assert out["partial_buckets"] == 1
    a = next(b for b in out["buckets"] if b["datetime"] == "a")
    assert a["consumption_kwh"] == 0.05  # only the reporting channel summed


def test_history_empty_fetch_is_error_not_zero(monkeypatch):
    _patch_stats(monkeypatch, {"sum": [], "history": []})
    out = json.loads(server._history("power-consumption", "dev1", "day", None, None))
    assert "no statistics" in out["error"]
    assert "totals" not in out  # must NOT report a fake 0 kWh


def test_history_falls_back_to_merging_history(monkeypatch):
    _patch_stats(monkeypatch, {"history": [
        [{"datetime": "a", "consumption": 100, "cost": 0.01}],
        [{"datetime": "a", "consumption": 50, "cost": 0.02}],  # second phase/channel
    ]})
    out = json.loads(server._history("power-consumption", "dev1", "day", None, None))
    assert out["source"] == "history-merge"
    assert out["buckets"][0]["consumption_kwh"] == 0.15  # 100+50 merged by datetime


def test_history_multiple_devices_requires_explicit_id(monkeypatch):
    monkeypatch.setattr(server, "_resolve", lambda d: ["a", "b"])
    out = json.loads(server._history("power-consumption", None, "day", None, None))
    assert "multiple devices" in out["error"]


def test_history_no_device_found(monkeypatch):
    monkeypatch.setattr(server, "_resolve", lambda d: [])
    out = json.loads(server._history("power-consumption", None, "day", None, None))
    assert "no device found" in out["error"]


def test_history_custom_requires_both_dates(monkeypatch):
    _patch_stats(monkeypatch, {"sum": [{"datetime": "a", "consumption": 1}]})
    out = json.loads(server._history("power-consumption", "dev1", "custom", None, None))
    assert "custom range requires" in out["error"]


# --- _post: cache + envelope (mocked _send) ----------------------------------

def _raise(exc):
    def f(*a, **k):
        raise exc
    return f


def test_post_caches_and_injects_auth(monkeypatch):
    server._cache.clear()
    calls = []

    def fake_send(method, url, **kw):
        calls.append(kw)
        return {"isok": True, "data": {"x": 1}}

    monkeypatch.setattr(server, "_send", fake_send)
    a = server._post("some/path", foo="bar")
    b = server._post("some/path", foo="bar")  # within TTL -> served from cache
    assert a == b == {"x": 1}
    assert len(calls) == 1  # second call did not hit the network
    assert calls[0]["data"]["auth_key"] == server._creds()[1]
    assert calls[0]["data"]["foo"] == "bar"


def test_post_raises_on_isok_false(monkeypatch):
    server._cache.clear()
    monkeypatch.setattr(server, "_send", lambda *a, **k: {"isok": False, "errors": {"x": "bad"}})
    with pytest.raises(RuntimeError, match="Shelly Cloud error"):
        server._post("p")


def test_post_does_not_cache_empty_data(monkeypatch):
    server._cache.clear()
    calls = 0

    def fake_send(*a, **k):
        nonlocal calls
        calls += 1
        return {"isok": True, "data": {}}

    monkeypatch.setattr(server, "_send", fake_send)
    server._post("p2")
    server._post("p2")
    assert calls == 2  # transient-empty result must not be pinned for the TTL


def test_devices_and_all_status_extract(monkeypatch):
    def fake_post(path, **k):
        return {"devices": {"id1": {"name": "x"}}} if "list" in path else {"devices_status": {"id1": {}}}

    monkeypatch.setattr(server, "_post", fake_post)
    assert server._devices() == {"id1": {"name": "x"}}
    assert server._all_status() == {"id1": {}}


# --- tool wrappers (mocked helpers) ------------------------------------------

def test_list_devices_maps_fields(monkeypatch):
    monkeypatch.setattr(server, "_devices", lambda: {"id1": {
        "id": "id1", "name": "Meter", "type": "SPEM", "category": "emeter",
        "gen": 2, "mode": "triphase", "cloud_online": True, "ip": "1.2.3.4"}})
    out = json.loads(server.list_devices())
    assert out[0]["name"] == "Meter" and out[0]["model"] == "SPEM"
    assert out[0]["online"] is True and out[0]["ip"] == "1.2.3.4"


def test_list_devices_error_boundary(monkeypatch):
    monkeypatch.setattr(server, "_devices", _raise(RuntimeError("api down")))
    out = json.loads(server.list_devices())
    assert out["error"] == "api down" and out["error_type"] == "RuntimeError"


def test_get_power_all_and_bad_id(monkeypatch):
    monkeypatch.setattr(server, "_all_status",
                        lambda: {"d1": {"device_status": {"switch:0": {"apower": 12}}}})
    monkeypatch.setattr(server, "_resolve", lambda d: ["d1", "ghost"])
    out = json.loads(server.get_power())
    assert out["d1"]["total_act_power_w"] == 12.0
    assert out["ghost"]["error"] == "device not found or not reporting"


def test_get_power_error_boundary(monkeypatch):
    monkeypatch.setattr(server, "_all_status", _raise(RuntimeError("boom")))
    assert "boom" in json.loads(server.get_power())["error"]


def test_get_energy_all_and_bad_id(monkeypatch):
    monkeypatch.setattr(server, "_all_status",
                        lambda: {"d1": {"device_status": {"switch:0": {"aenergy": {"total": 3000}}}}})
    monkeypatch.setattr(server, "_resolve", lambda d: ["d1", "ghost"])
    out = json.loads(server.get_energy())
    assert out["d1"]["total_consumed_kwh"] == 3.0
    assert out["ghost"]["error"] == "device not found or not reporting"


def test_summary_includes_partial_warnings(monkeypatch):
    monkeypatch.setattr(server, "_devices", lambda: {"d1": {"name": "M", "type": "T", "cloud_online": True}})
    monkeypatch.setattr(server, "_all_status",
                        lambda: {"d1": {"device_status": {"switch:0": {"apower": None}}}})
    monkeypatch.setattr(server, "_resolve", lambda d: ["d1"])
    out = json.loads(server.get_consumption_summary())["d1"]
    assert out["partial"] is True and out["warnings"]
    assert out["name"] == "M"


def test_summary_device_not_found(monkeypatch):
    monkeypatch.setattr(server, "_devices", lambda: {"d1": {"name": "M"}})
    monkeypatch.setattr(server, "_all_status", lambda: {})
    monkeypatch.setattr(server, "_resolve", lambda d: ["d1"])
    out = json.loads(server.get_consumption_summary())["d1"]
    assert out["error"] == "device not found or not reporting"
    assert out["name"] == "M"  # metadata still surfaced for an offline device


def test_get_device_status_unwraps(monkeypatch):
    monkeypatch.setattr(server, "_post", lambda path, **k: {"device_status": {"x": 1}})
    assert json.loads(server.get_device_status("d1")) == {"x": 1}


def test_get_device_status_error_boundary(monkeypatch):
    monkeypatch.setattr(server, "_post", _raise(RuntimeError("rate-limited (HTTP 429)")))
    assert "429" in json.loads(server.get_device_status("d1"))["error"]


def test_temp_extracts():
    assert server._temp({"temperature:0": {"tC": 55}}) == 55
    assert server._temp({"switch:0": {}}) is None


# --- history tool wrappers end-to-end (the try/except error boundary) ---------

def test_get_consumption_history_happy_path(monkeypatch):
    _patch_stats(monkeypatch, {"sum": [{"datetime": "a", "consumption": 500, "cost": 0.1}]})
    out = json.loads(server.get_consumption_history(device_id="dev1", date_range="day"))
    assert out["metric"] == "power-consumption"
    assert out["totals"]["consumption_kwh"] == 0.5


def test_get_consumption_history_error_boundary(monkeypatch):
    monkeypatch.setattr(server, "_stats", _raise(RuntimeError("rate-limited (HTTP 429)")))
    out = json.loads(server.get_consumption_history(device_id="dev1"))
    assert "429" in out["error"]


def test_get_net_energy_history_happy_and_error(monkeypatch):
    _patch_stats(monkeypatch, {"sum": [{"datetime": "a", "active_net": -200}]})
    out = json.loads(server.get_net_energy_history(device_id="dev1", date_range="day"))
    assert out["metric"] == "net-energy"
    assert out["buckets"][0]["consumption_kwh"] == -0.2
    monkeypatch.setattr(server, "_stats", _raise(RuntimeError("boom")))
    assert "boom" in json.loads(server.get_net_energy_history(device_id="dev1"))["error"]


# --- _history: net-energy via the history-merge fallback ----------------------

def test_history_net_energy_merge_uses_active_net(monkeypatch):
    _patch_stats(monkeypatch, {"history": [
        [{"datetime": "a", "active_net": 300}],
        [{"datetime": "a", "active_net": -100}],  # second channel, signed
    ]})
    out = json.loads(server._history("net-energy", "dev1", "day", None, None))
    assert out["source"] == "history-merge"
    assert out["buckets"][0]["consumption_kwh"] == 0.2  # (300-100)/1000


# --- _history: merge-path gaps are counted, not silently dropped --------------

def test_history_merge_counts_missing_datetimes_as_gaps(monkeypatch):
    _patch_stats(monkeypatch, {"history": [
        [{"datetime": "a", "missing": True}, {"datetime": "b", "consumption": 100}],
    ]})
    out = json.loads(server._history("power-consumption", "dev1", "day", None, None))
    assert out["source"] == "history-merge"
    assert out["gaps"] == 1 and out["partial"] is True  # "a" reported by no channel
    assert "partial_buckets" not in out  # "a" is a full gap, not a partial bucket
    assert len(out["buckets"]) == 1  # only "b"


def test_history_merge_partial_phase_bucket_is_flagged(monkeypatch):
    # "a" is missing in one channel but reported by another -> NOT a gap (it has a
    # bucket), but the bucket is summed from a subset of phases, so it must be flagged.
    _patch_stats(monkeypatch, {"history": [
        [{"datetime": "a", "missing": True}, {"datetime": "b", "consumption": 100}],
        [{"datetime": "a", "consumption": 70}],  # another channel DID report "a"
    ]})
    out = json.loads(server._history("power-consumption", "dev1", "day", None, None))
    assert "gaps" not in out                # "a" was reported somewhere
    assert out["partial"] is True and out["partial_buckets"] == 1
    a = next(b for b in out["buckets"] if b["datetime"] == "a")
    assert a["consumption_kwh"] == 0.07     # summed from the one reporting channel


def test_history_merge_partial_and_gap_counts_are_independent(monkeypatch):
    # Two partial datetimes (a, b) + one full gap (g) in one payload — pins that
    # partial_buckets counts only datetimes that survived into `merged`, guarding
    # against a `len(missing_at)` regression that would fold the full gap in too.
    _patch_stats(monkeypatch, {"history": [
        [{"datetime": "a", "missing": True}, {"datetime": "b", "consumption": 100},
         {"datetime": "g", "missing": True}],
        [{"datetime": "a", "consumption": 70}, {"datetime": "b", "missing": True},
         {"datetime": "g", "missing": True}],
    ]})
    out = json.loads(server._history("power-consumption", "dev1", "day", None, None))
    assert out["gaps"] == 1            # only "g" (no channel reported it)
    assert out["partial_buckets"] == 2  # "a" and "b" (subset of phases), not "g"
    assert out["partial"] is True
    assert len(out["buckets"]) == 2   # a, b; g excluded


# --- _history: 200-OK error body is surfaced, not masked ---------------------

def test_history_surfaces_ok_status_error_body(monkeypatch):
    _patch_stats(monkeypatch, {"isok": False, "errors": {"code": 1, "message": "bad key"}})
    out = json.loads(server._history("power-consumption", "dev1", "day", None, None))
    assert "Shelly statistics error" in out["error"]
    assert "no statistics" not in out["error"]  # not masked by the generic message


# --- _resolve: real sorting (not mocked) -------------------------------------

def test_resolve_enumerates_inventory_sorted(monkeypatch):
    # resolves from the device list (not status) so offline devices aren't dropped
    monkeypatch.setattr(server, "_devices", lambda: {"c": {}, "a": {}, "b": {}})
    assert server._resolve(None) == ["a", "b", "c"]
    assert server._resolve("only-this") == ["only-this"]  # explicit id passes through


def test_get_power_all_marks_offline_device(monkeypatch):
    # device "off" is in inventory but absent from status -> explicit marker, not dropped
    monkeypatch.setattr(server, "_devices", lambda: {"d1": {}, "off": {}})
    monkeypatch.setattr(server, "_all_status",
                        lambda: {"d1": {"device_status": {"switch:0": {"apower": 9}}}})
    out = json.loads(server.get_power())
    assert out["d1"]["total_act_power_w"] == 9.0
    assert out["off"]["error"] == "device not found or not reporting"  # not vanished


# --- mixed gen1/gen2 component families summed in one status -----------------

def test_live_power_mixed_families_summed():
    st = {"em:0": {"total_act_power": 100}, "switch:0": {"apower": 50},
          "meters": [{"power": 5}]}
    out = server._live_power(st)
    assert out["total_act_power_w"] == 155.0
    assert "em:0" in out["phases"] and "switch:0" in out["channels"]


def test_cumulative_mixed_families_summed():
    st = {"emdata:0": {"total_act": 1000}, "switch:0": {"aenergy": {"total": 2000}}}
    out = server._cumulative_energy(st)
    assert out["total_consumed_kwh"] == 3.0


# --- _default_from week (the one branch with real arithmetic) ----------------

def test_default_from_week_is_a_monday_midnight():
    s = server._default_from("week")
    assert s.endswith("00:00:00")
    assert datetime.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").weekday() == 0
