"""Which Java (hence which itzg image tag) a Minecraft version needs.

Mojang's version metadata states it per release
(`javaVersion.majorVersion`: 26.4.1 -> 25, 1.21.11 -> 21, 1.20.4 -> 17,
1.17.1 -> 16, 1.16.5 -> 8). PAPER and FABRIC run on the same Java as the
vanilla version they target. When Mojang cannot be reached, a built-in table
gives the same answers for release versions.
"""

from __future__ import annotations

import json
import time
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from mcctl.settings import JAVA_KEY, JAVA_TAGS, SettingsError, parse_version

MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"

Fetch = Callable[[str], dict]


def fetch_json(url: str, timeout: float = 10) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "mcctl"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https URLs
        return json.load(resp)


def fallback_java(version: str) -> int:
    """Mojang's requirements for release versions, for when offline."""
    v = parse_version(version)
    if v is None:
        return JAVA_TAGS[-1]
    if v[0] >= 2:  # year-based numbering (26.1, 26.4.1, ...) needs Java 25
        return 25
    minor, patch = (v[1:] + (0, 0))[:2]
    if (minor, patch) >= (20, 5):
        return 21
    if minor >= 18:
        return 17
    if minor == 17:
        return 16
    return 8


def tag_for(required: int) -> int:
    """The oldest published itzg Java tag that satisfies the requirement."""
    return next((t for t in JAVA_TAGS if t >= required), JAVA_TAGS[-1])


def image_repo(image: str) -> str:
    """docker.io/itzg/minecraft-server:java21 -> docker.io/itzg/minecraft-server"""
    name, sep, tag = image.rpartition(":")
    return name if sep and "/" not in tag else image


@dataclass
class Resolver:
    """Looks versions up in Mojang's manifest; caches per process."""

    fetch: Fetch = fetch_json
    ttl: float = 3600
    _manifest: dict | None = field(default=None, init=False)
    _fetched_at: float = field(default=0.0, init=False)
    _majors: dict[str, int] = field(default_factory=dict, init=False)

    def manifest(self) -> dict | None:
        if self._manifest is None or time.monotonic() - self._fetched_at > self.ttl:
            try:
                self._manifest = self.fetch(MANIFEST_URL)
                self._fetched_at = time.monotonic()
            except Exception:  # noqa: BLE001 - offline is fine, see fallback_java
                return self._manifest
        return self._manifest

    def resolve(self, version: str) -> str:
        """LATEST / SNAPSHOT -> the concrete id (as itzg resolves them)."""
        latest = (self.manifest() or {}).get("latest", {})
        if version.upper() == "LATEST":
            return latest.get("release", version)
        if version.upper() == "SNAPSHOT":
            return latest.get("snapshot", version)
        return version

    def exists(self, version: str) -> bool | None:
        """True/False if Mojang knows the version; None if we cannot tell."""
        manifest = self.manifest()
        if manifest is None:
            return None
        if version.upper() in ("LATEST", "SNAPSHOT"):
            return True
        return any(v.get("id") == version for v in manifest.get("versions", []))

    def required_java(self, version: str) -> tuple[int, str]:
        """(major, where the answer came from)."""
        vid = self.resolve(version)
        if vid in self._majors:
            return self._majors[vid], "Mojang"
        entry = next(
            (v for v in (self.manifest() or {}).get("versions", []) if v.get("id") == vid),
            None,
        )
        if entry:
            try:
                major = int(self.fetch(entry["url"])["javaVersion"]["majorVersion"])
            except Exception:  # noqa: BLE001
                pass
            else:
                self._majors[vid] = major
                return major, "Mojang"
        return fallback_java(vid), "built-in table"


def desired_image(
    current_image: str, settings: Mapping[str, str], resolver: Resolver
) -> tuple[str, str]:
    """(image, reason) for a world's effective settings. The repository is
    kept from the running Deployment; only the javaN tag is chosen."""
    repo = image_repo(current_image)
    override = settings.get(JAVA_KEY)
    if override:
        if not override.isdigit() or int(override) not in JAVA_TAGS:
            raise SettingsError(f"{JAVA_KEY} must be one of {', '.join(map(str, JAVA_TAGS))}")
        return f"{repo}:java{override}", f"{JAVA_KEY}={override}"
    version = settings.get("VERSION") or "LATEST"
    required, source = resolver.required_java(version)
    tag = tag_for(required)
    return f"{repo}:java{tag}", f"{version} needs Java {required} ({source})"
