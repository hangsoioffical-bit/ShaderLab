"""Hardware-adapter safety state, enforced in code.

* Identity pinning. ``hw:N`` is only an index into DXGI's enumeration order,
  which follows the display configuration. Each allowed hardware selector is
  pinned to a PCI address (from ``adapter_pins`` in config.json, or recorded on
  first use in ``<home>/adapter_pins.json``). A run is refused if the selector
  now points at a different device, and the runner re-checks the address
  before it creates a device.
* Fault circuit breaker. A hang (TDR), device removal or fence timeout on a
  hardware adapter pauses that adapter for ``COOLDOWN_S``; ``MAX_FAULTS`` within
  ``WINDOW_S`` disables it until a human deletes ``<home>/gpu_faults.json``.
  Repeated TDRs can otherwise escalate to a system bugcheck.
"""

from __future__ import annotations

import json
import secrets
import time
from pathlib import Path

from .errors import E_POLICY, ShaderLabError
from .store import utcnow

COOLDOWN_S = 300
WINDOW_S = 24 * 3600
MAX_FAULTS = 2

HANG_CODES = ("0x887a0006",)  # DXGI_ERROR_DEVICE_HUNG
REMOVED_CODES = ("0x887a0005", "0x887a0007", "0x887a0020")  # REMOVED, RESET, DRIVER_INTERNAL_ERROR


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return default


def _write_json(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp" + secrets.token_hex(4))
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(path)


def classify_fault(error: dict | None) -> str | None:
    """'hang' | 'removed' | 'timeout' | None for a runner error document."""
    if not error:
        return None
    text = f"{error.get('hresult', '')} {error.get('message', '')}".lower()
    if any(c in text for c in HANG_CODES):
        return "hang"
    if any(c in text for c in REMOVED_CODES) or "device removed" in text:
        return "removed"
    if error.get("stage") == "timeout" or "timed out" in text:
        return "timeout"
    return None


class GpuSafety:
    def __init__(self, home: Path, config_pins: dict[str, str] | None = None):
        self.home = home
        self.config_pins = {k: str(v).lower() for k, v in (config_pins or {}).items()}
        self.pin_file = home / "adapter_pins.json"
        self.fault_file = home / "gpu_faults.json"

    # ------------------------------------------------------------ identity
    def pins(self) -> dict:
        recorded = _read_json(self.pin_file, {})
        out = {k: {"pci": v.get("pci"), "source": "first_use", "description": v.get("description"),
                   "first_seen": v.get("first_seen")} for k, v in recorded.items() if isinstance(v, dict)}
        out.update({k: {"pci": v, "source": "config"} for k, v in self.config_pins.items()})
        return out

    def check_identity(self, selector: str, adapter: dict | None) -> str:
        """Return the PCI address the runner must find at ``selector``, or raise E_POLICY."""
        if adapter is None:
            raise ShaderLabError(E_POLICY, f"adapter {selector} is not present on this machine")
        pci = (adapter.get("pci") or "").lower()
        if not pci:
            raise ShaderLabError(E_POLICY, f"adapter {selector} reports no PCI address; its identity cannot be verified")
        pinned = self.config_pins.get(selector)
        if pinned is None:
            recorded = _read_json(self.pin_file, {})
            entry = recorded.get(selector)
            if entry is None:
                recorded[selector] = {"pci": pci, "description": adapter.get("description"),
                                      "vendor_id": adapter.get("vendor_id"), "device_id": adapter.get("device_id"),
                                      "first_seen": utcnow()}
                _write_json(self.pin_file, recorded)
                return pci
            pinned = str(entry.get("pci", "")).lower()
        if pinned != pci:
            raise ShaderLabError(
                E_POLICY,
                f"{selector} now refers to PCI {pci}, but it is pinned to {pinned}; adapter order changed",
                f"a human must confirm the device and update adapter_pins in config.json or delete {self.pin_file.name}",
            )
        return pci

    # ------------------------------------------------------------ faults
    def faults(self) -> list[dict]:
        data = _read_json(self.fault_file, [])
        return data if isinstance(data, list) else []

    def check_breaker(self, selector: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        mine = [f for f in self.faults() if f.get("adapter") == selector and isinstance(f.get("t"), (int, float))]
        recent = [f for f in mine if now - f["t"] < WINDOW_S]
        if len(recent) >= MAX_FAULTS:
            raise ShaderLabError(
                E_POLICY,
                f"{selector} is disabled after {len(recent)} device faults in 24 h (last: {recent[-1].get('kind')} in {recent[-1].get('run')})",
                f"use warp; a human must review and delete {self.fault_file.name} to re-enable it",
            )
        if recent and now - recent[-1]["t"] < COOLDOWN_S:
            wait = int(COOLDOWN_S - (now - recent[-1]["t"]))
            raise ShaderLabError(
                E_POLICY,
                f"{selector} is cooling down for {wait}s after a device fault ({recent[-1].get('kind')} in {recent[-1].get('run')})",
                "use warp meanwhile; repeated GPU faults can crash the system",
            )

    def record_fault(self, selector: str, kind: str, run_id: str, message: str) -> None:
        data = self.faults()[-50:]
        data.append({"t": time.time(), "when": utcnow(), "adapter": selector, "kind": kind, "run": run_id,
                     "message": message[:300]})
        self.fault_file.parent.mkdir(parents=True, exist_ok=True)
        _write_json(self.fault_file, data)
