"""Live smoke test against the real Shelly Cloud API — exercises EVERY tool and
underlying HTTP endpoint with parameter variations. Reads creds from the env
(source secret.env first). Paced to ~1 req/s to respect the cloud rate limit.

Run as a script: `python live_smoke.py` (exits non-zero if any call fails).

Underlying endpoints covered:
  POST /interface/device/list            (list_devices)
  POST /device/all_status                (get_power / get_energy / summary)
  POST /device/status                    (get_device_status)
  GET  /v2/statistics/power-consumption/em-3p   (get_consumption_history)
  GET  /v2/statistics/net-energy/em-3p          (get_net_energy_history)
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable

import server

PACE = 1.4       # seconds between calls; cloud is ~1 req/s
_PREVIEW = 900   # chars of each response body to echo

Result = tuple[str, bool, str, str]  # (label, ok, note, endpoint)


def _evaluate(data: Any, expect_error: bool) -> tuple[bool, str]:
    """Decide pass/fail for one response. An empty-but-ok payload (no devices, empty
    list, top-level error) is a FAIL — '0 / nothing' must not pass as success, the
    very invariant the server enforces. A nested per-device error (the unknown-device
    marker) still passes, since the top-level payload is non-empty and not an error."""
    if expect_error:
        ok = isinstance(data, dict) and "error" in data
        return ok, (data.get("error", "") if isinstance(data, dict) else "")
    if isinstance(data, list):
        ok = len(data) > 0
    elif isinstance(data, dict):
        ok = len(data) > 0 and "error" not in data
    else:
        ok = False
    if ok:
        return True, ""
    note = data.get("error", "empty response") if isinstance(data, dict) else "empty/invalid"
    return False, note


def run(results: list[Result], label: str, fn: Callable[[], str], *,
        expect_error: bool = False, endpoint: str = "") -> Any:
    """Invoke one tool, record pass/fail into `results`, and echo a preview."""
    time.sleep(PACE)
    try:
        data = json.loads(fn())
    except Exception as e:  # a tool raising is itself a failure
        results.append((label, False, f"raised {type(e).__name__}: {e}", endpoint))
        print(f"\n## {label}  [FAIL] raised {e}")
        return None
    ok, note = _evaluate(data, expect_error)
    results.append((label, ok, note, endpoint))
    n = len(data) if isinstance(data, (list, dict)) else "-"
    print(f"\n## {label}  [{'OK' if ok else 'FAIL'}]  ({n} items){'  ' + note if note else ''}")
    print(json.dumps(data, indent=2)[:_PREVIEW])
    return data


def _print_summary(results: list[Result]) -> int:
    """Print the run summary; return a process exit code (0 = all passed)."""
    print("\n" + "=" * 60)
    endpoints = sorted({e for _, _, _, e in results if e})
    passed = sum(1 for _, ok, _, _ in results if ok)
    print(f"SMOKE SUMMARY: {passed}/{len(results)} calls ok across {len(endpoints)} endpoints")
    for label, ok, note, ep in results:
        print(f"  [{'OK ' if ok else 'FAIL'}] {label:42s} {ep}")
    print("\nEndpoints exercised:")
    for e in endpoints:
        print(f"  - {e}")
    return 0 if passed == len(results) else 1


def main() -> int:
    results: list[Result] = []

    def call(*args: Any, **kwargs: Any) -> Any:
        return run(results, *args, **kwargs)

    # 1) inventory
    devs = call("list_devices", server.list_devices, endpoint="POST /interface/device/list")
    dev_id = str(devs[0]["id"]) if isinstance(devs, list) and devs else None
    print(f"\n(device_id = {dev_id})")

    # 2) live status family (POST /device/all_status, cached briefly)
    call("get_power (all)", server.get_power, endpoint="POST /device/all_status")
    call("get_energy (all)", server.get_energy, endpoint="POST /device/all_status")
    call("get_consumption_summary (all)", server.get_consumption_summary, endpoint="POST /device/all_status")
    if dev_id:
        call("get_power (by id)", lambda: server.get_power(dev_id), endpoint="POST /device/all_status")
        call("get_energy (by id)", lambda: server.get_energy(dev_id), endpoint="POST /device/all_status")

    # 3) history — every named range (GET power-consumption/em-3p)
    for rng in ("day", "week", "month", "year"):
        call(f"get_consumption_history ({rng})",
             lambda r=rng: server.get_consumption_history(date_range=r),
             endpoint="GET /v2/statistics/power-consumption/em-3p")

    # 4) net-energy history (GET net-energy/em-3p)
    for rng in ("day", "week"):
        call(f"get_net_energy_history ({rng})",
             lambda r=rng: server.get_net_energy_history(date_range=r),
             endpoint="GET /v2/statistics/net-energy/em-3p")

    # 5) custom range (valid + invalid)
    call("get_consumption_history (custom valid)",
         lambda: server.get_consumption_history(
             date_range="custom", date_from="2026-06-21 00:00:00", date_to="2026-06-22 00:00:00"),
         endpoint="GET /v2/statistics/power-consumption/em-3p")
    call("get_consumption_history (custom missing dates)",
         lambda: server.get_consumption_history(date_range="custom"),
         expect_error=True, endpoint="(validation)")

    # 6) raw status (POST /device/status) + unknown-device marker
    if dev_id:
        call("get_device_status (by id)", lambda: server.get_device_status(dev_id),
             endpoint="POST /device/status")
    call("get_power (bad id -> marker)", lambda: server.get_power("does-not-exist-000000"),
         endpoint="POST /device/all_status")

    return _print_summary(results)


if __name__ == "__main__":
    raise SystemExit(main())
