"""Guard against version drift across miband-sync/pyproject.toml, server.json, and extension manifests."""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _read_pyproject_version() -> str:
    text = (REPO_ROOT / "miband-sync" / "pyproject.toml").read_text(encoding="utf-8")
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10 compatibility
        match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
        assert match, "version not found in miband-sync/pyproject.toml"
        return match.group(1)
    return tomllib.loads(text)["project"]["version"]


def test_manifest_versions_stay_in_sync() -> None:
    version = _read_pyproject_version()

    server = json.loads((REPO_ROOT / "server.json").read_text(encoding="utf-8"))
    assert server["version"] == version
    oci_pkgs = [p for p in server.get("packages", []) if p.get("registryType") == "oci"]
    assert oci_pkgs, "server.json must declare an OCI package entry"
    for pkg in oci_pkgs:
        assert pkg["identifier"].endswith(f":{version}"), pkg["identifier"]

    gemini_ext = json.loads((REPO_ROOT / "gemini-extension.json").read_text(encoding="utf-8"))
    assert gemini_ext["version"] == version

    mcp_cfg = (REPO_ROOT / ".mcp.json").read_text(encoding="utf-8")
    assert f"ghcr.io/jasonatafricanow/miband-mcp:{version}" in mcp_cfg
