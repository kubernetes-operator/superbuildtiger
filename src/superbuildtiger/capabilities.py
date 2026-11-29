"""Release-pinned capability validation interface.

The UI and planner must not hard-code upstream OS/engine combinations. A capability
catalog is evaluated per engine and returns one of:

- SUPPORTED   : combination is in a release-pinned, Playce-verified matrix
- UNCONFIRMED : not certified (or catalog not release-pinned) -> plan allowed, install blocked
- UNSUPPORTED : known impossible/forbidden combination -> plan BLOCKED

The shipped `catalog/capabilities.json` is intentionally empty and not release-pinned,
so every combination evaluates to UNCONFIRMED until a tested release catalog exists.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

SUPPORTED = "SUPPORTED"
UNCONFIRMED = "UNCONFIRMED"
UNSUPPORTED = "UNSUPPORTED"

CATALOG_DIR = Path(__file__).resolve().parents[2] / "catalog"


@dataclass
class CapabilityResult:
    engine: str
    status: str
    reasons: list[str] = field(default_factory=list)
    catalog_release: str | None = None

    def as_dict(self) -> dict:
        return {
            "engine": self.engine,
            "status": self.status,
            "reasons": list(self.reasons),
            "catalog_release": self.catalog_release,
        }


class CapabilityCatalog:
    def __init__(self, capabilities: dict, engines: dict):
        self.capabilities = capabilities or {}
        self.engines = {e["id"]: e for e in (engines or {}).get("engines", [])}

    @classmethod
    def load(cls, directory: Path = CATALOG_DIR) -> "CapabilityCatalog":
        caps = json.loads((directory / "capabilities.json").read_text(encoding="utf-8"))
        engines = json.loads((directory / "engines.json").read_text(encoding="utf-8"))
        return cls(caps, engines)

    @staticmethod
    def _match(entry: dict, engine: str, os_name: str, os_release: str, arch: str) -> bool:
        return (
            entry.get("engine") == engine
            and str(entry.get("os", "")).lower() == (os_name or "").lower()
            and str(entry.get("os_release", "")) == (os_release or "")
            and entry.get("arch") == arch
        )

    def evaluate(self, engine: str, os_name: str | None, os_release: str | None,
                 arch: str | None, kubernetes_version: str | None = None) -> CapabilityResult:
        release = self.capabilities.get("release") if self.capabilities.get("release_pinned") else None
        if engine not in self.engines:
            return CapabilityResult(engine, UNSUPPORTED, [f"engine '{engine}' is not in the engine catalog"], release)
        for entry in self.capabilities.get("unsupported", []):
            if self._match(entry, engine, os_name or "", os_release or "", arch or ""):
                return CapabilityResult(engine, UNSUPPORTED, [entry.get("reason", "combination explicitly unsupported")], release)
        reasons: list[str] = []
        if not self.capabilities.get("release_pinned"):
            reasons.append("capability catalog is not release-pinned")
        if not os_release:
            reasons.append("OS release not fixed")
        if not kubernetes_version:
            reasons.append("Kubernetes version not pinned")
        if not reasons:
            for entry in self.capabilities.get("playce_verified_matrix", []):
                if self._match(entry, engine, os_name or "", os_release or "", arch or "") and (
                    not entry.get("kubernetes_versions") or kubernetes_version in entry["kubernetes_versions"]
                ):
                    return CapabilityResult(engine, SUPPORTED, ["release-pinned Playce verified combination"], release)
            reasons.append("combination not present in Playce verified matrix")
        return CapabilityResult(engine, UNCONFIRMED, reasons, release)
