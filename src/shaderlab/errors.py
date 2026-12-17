"""Predictable, machine-readable error codes for every ShaderLab tool."""

from __future__ import annotations

# Stable error codes. Agents may branch on these; never rename them.
E_INPUT = "E_INPUT"  # malformed or out-of-range argument
E_LIMIT = "E_LIMIT"  # request exceeds a configured resource limit
E_POLICY = "E_POLICY"  # forbidden by safety policy (e.g. adapter not allowed)
E_NOT_FOUND = "E_NOT_FOUND"  # unknown id / artifact / file
E_TOOLCHAIN = "E_TOOLCHAIN"  # compiler / validator not installed or unusable
E_BACKEND = "E_BACKEND"  # execution backend missing or failed to start
E_BUSY = "E_BUSY"  # GPU lock not acquired in time
E_TIMEOUT = "E_TIMEOUT"  # bounded execution time exceeded
E_INTERNAL = "E_INTERNAL"  # bug in ShaderLab itself


class ShaderLabError(Exception):
    """An expected failure that maps to a stable error code."""

    def __init__(self, code: str, message: str, hint: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def to_dict(self) -> dict:
        d = {"code": self.code, "message": self.message}
        if self.hint:
            d["hint"] = self.hint
        return d
