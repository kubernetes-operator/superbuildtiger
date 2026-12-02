"""Supported node operating systems per Kubespray release.

The list comes from the release's own README ("## Supported Linux Distributions"). The builder records it in
asset-manifest.json when it fetches a release (`supported_os`), so the design UI's OS choices follow whatever
the pinned Kubespray release supports. Releases without a local asset set fall back to the catalog default.
"""
from __future__ import annotations

import json
import re
import tarfile
from pathlib import Path

from .builder import os_key_for

DEBIAN_CODENAMES = {"buster": "10", "bullseye": "11", "bookworm": "12", "trixie": "13", "forky": "14"}
# README product names → the name the design stores (os field = "<name> <release>")
_NAME_FIX = {"CentOS Stream / RHEL": ["CentOS Stream", "RHEL"]}
_LINE = re.compile(r"^-\s+\*\*(?P<name>[^*]+)\*\*\s*(?P<rest>.*)$")


def _versions(rest: str) -> tuple[list[str], bool, str]:
    note = ""
    experimental = "experimental" in rest.lower()
    m = re.search(r"\(([^)]*)\)", rest)
    if m:
        note = re.sub(r"\[([^\]]+)\]\(\S*", r"\1", m.group(1)).strip()
        rest = rest[: m.start()]
    vers = []
    for tok in re.split(r"[,/]", rest):
        tok = tok.strip()
        if not tok:
            continue
        low = tok.lower()
        if low in DEBIAN_CODENAMES:
            vers.append(DEBIAN_CODENAMES[low])
        elif re.match(r"^\d+(\.\d+|\.x)?$", tok):
            vers.append(tok)
        elif re.match(r"^v?\d", tok) or tok.lower() in ("tumbleweed", "leap 15.x"):
            vers.append(tok)
        elif tok.lower().startswith("leap"):
            vers.append(tok)
    return vers, experimental, note


def parse_supported_os(readme: str) -> list[dict]:
    """[{"name","release","label","experimental","note","offline_repo"}] from a Kubespray README."""
    m = re.search(r"^## Supported Linux Distributions\s*$(.*?)^## ", readme, re.M | re.S)
    if not m:
        return []
    out: list[dict] = []
    for line in m.group(1).splitlines():
        lm = _LINE.match(line.strip())
        if not lm:
            continue
        names = _NAME_FIX.get(lm.group("name").strip(), [lm.group("name").strip()])
        vers, experimental, note = _versions(lm.group("rest"))
        for name in names:
            for v in vers or [""]:
                only = re.search(r"experimental in (\d+)", note)
                exp = (v == only.group(1)) if only else experimental
                key = os_key_for(name, v)
                out.append({"name": name, "release": v, "label": f"{name} {v}".strip(), "experimental": bool(exp),
                            "note": note, "offline_repo": key})
    return out


def readme_from_source(source_tar: Path) -> str | None:
    try:
        with tarfile.open(source_tar, "r:*") as tf:
            for mem in tf:
                if mem.isfile() and mem.name.count("/") == 1 and mem.name.endswith("/README.md"):
                    return tf.extractfile(mem).read().decode("utf-8", errors="replace")
    except (OSError, tarfile.TarError):
        return None
    return None


_CACHE: dict[str, tuple[float, list[dict]]] = {}


def supported_os_for_release(assets_root: Path | None, tag: str) -> list[dict] | None:
    """From any local asset set of `tag`: manifest `supported_os`, else parse the bundled source README."""
    if not assets_root:
        return None
    for mf in sorted(Path(assets_root).glob(f"kubespray/{tag}/*/k8s-*/asset-manifest.json")):
        try:
            m = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if m.get("supported_os"):
            return m["supported_os"]
        src = next(mf.parent.glob("kubespray-*.tar.gz"), None)
        if src is None:
            continue
        mt = src.stat().st_mtime
        hit = _CACHE.get(str(src))
        if hit and hit[0] == mt:
            return hit[1]
        text = readme_from_source(src)
        if text:
            lst = parse_supported_os(text)
            _CACHE[str(src)] = (mt, lst)
            return lst
    return None
