"""Release-pinned engine release catalog and pin/retention policy.

Policy (Kubespray): unit = minor release line, default pin = latest line - `pin_offset`,
and the Package Builder retains assets for the newest `retain_window` lines.
Versions live in `catalog/<engine>-releases.json`, never in UI code.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

CATALOG_DIR = Path(__file__).resolve().parents[2] / "catalog"
UNSET_VALUES = {"", "default", "승인 릴리스 미지정", "미정", None}
_LINE_RE = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?$")


def _ver(line: str) -> tuple[int, ...]:
    return tuple(int(x) for x in line.split("."))


@dataclass
class ReleaseResolution:
    requested: str | None
    ok: bool
    line: dict | None
    role: str | None          # "pinned-default" | "retained"
    error: str | None = None

    def as_dict(self, catalog: "EngineReleaseCatalog") -> dict:
        d = {
            "engine": catalog.engine,
            "requested": self.requested,
            "resolved": bool(self.ok),
            "role": self.role,
            "policy": catalog.policy_summary(),
            "playce_verified": catalog.playce_verified,
        }
        if self.line:
            d.update({k: self.line.get(k) for k in ("line", "tag", "commit", "published", "kubernetes_default", "kubernetes_minors")})
        if self.error:
            d["error"] = self.error
        return d


class EngineReleaseCatalog:
    def __init__(self, data: dict):
        self.data = data
        self.engine = data["engine"]
        pol = data.get("policy", {})
        self.pin_offset = int(pol.get("pin_offset", 1))
        self.retain_window = int(pol.get("retain_window", 6))
        self.playce_verified = bool(data.get("playce_verified"))
        self.lines = sorted(data.get("lines", []), key=lambda r: _ver(r["line"]), reverse=True)
        if len(self.lines) <= self.pin_offset:
            raise ValueError("release catalog has too few lines for the pin policy")

    @classmethod
    def load(cls, engine: str = "kubespray", directory: Path = CATALOG_DIR) -> "EngineReleaseCatalog | None":
        f = directory / f"{engine}-releases.json"
        return cls(json.loads(f.read_text(encoding="utf-8"))) if f.exists() else None

    @property
    def latest(self) -> dict:
        return self.lines[0]

    @property
    def pinned(self) -> dict:
        return self.lines[self.pin_offset]

    @property
    def retained(self) -> list[dict]:
        return self.lines[: self.retain_window]

    def policy_summary(self) -> dict:
        return {"pin": f"latest-{self.pin_offset}", "retain": f"latest..latest-{self.retain_window - 1}",
                "latest_tag": self.latest["tag"], "pinned_tag": self.pinned["tag"],
                "retained_tags": [r["tag"] for r in self.retained]}

    def resolve(self, requested) -> ReleaseResolution:
        req = requested.strip() if isinstance(requested, str) else requested
        if req in UNSET_VALUES:
            return ReleaseResolution(requested, True, self.pinned, "pinned-default")
        m = _LINE_RE.match(str(req))
        if not m:
            return ReleaseResolution(requested, False, None, None, f"'{req}' is not a release identifier (e.g. {self.pinned['tag']})")
        line = f"{m.group(1)}.{m.group(2)}"
        for i, r in enumerate(self.retained):
            if r["line"] == line and (m.group(3) is None or r["tag"].lstrip("v") == str(req).lstrip("v")):
                return ReleaseResolution(requested, True, r, "pinned-default" if i == self.pin_offset else "retained")
        return ReleaseResolution(requested, False, None, None,
                                 f"{req} is outside the retained window {[r['tag'] for r in self.retained]}")

    def _role(self, i: int) -> str:
        if i == self.pin_offset:
            return "pinned-default"
        if i == 0:
            return "latest"
        return "retained" if i < self.retain_window else "not-retained"

    def as_dict(self) -> dict:
        return {
            "engine": self.engine,
            "source": self.data.get("source"),
            "retrieved_at": self.data.get("retrieved_at"),
            "playce_verified": self.playce_verified,
            "notice": self.data.get("notice"),
            "policy": self.policy_summary(),
            "lines": [{**r, "role": self._role(i), "retained": i < self.retain_window} for i, r in enumerate(self.lines)],
        }
