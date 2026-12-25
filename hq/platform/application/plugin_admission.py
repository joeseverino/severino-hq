"""The image runs exactly the extensions its lock names, or it does not start.

The composition writes the lock from the packages at the commit its tree pins
(tools/pipeline/compose_plugins.py), inside the image, whose signature root
verifies before it runs it (controller/host/deploy.go).
"""

import json
import os
import re
from importlib.metadata import PackageNotFoundError, version as package_version
from pathlib import Path
from typing import Any, NoReturn, Protocol

from django.core.exceptions import ImproperlyConfigured


class AdmittedPlugin(Protocol):
    """The admission-facing slice of a plugin manifest. Read-only, as the
    frozen manifest is."""

    @property
    def id(self) -> str:
        """The plugin id."""

    @property
    def version(self) -> str:
        """The release the manifest declares."""

    @property
    def distribution(self) -> str:
        """The wheel distribution name."""

    @property
    def api_version(self) -> int:
        """The plugin API the manifest targets."""

    @property
    def source_repository(self) -> str:
        """The repository the wheel was built from."""


SHA256 = re.compile(r"^[0-9a-f]{64}$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")
HOST = "severino-hq"
LOCK_KEYS = {
    "plugin",
    "version",
    "distribution",
    "plugin_api_version",
    "source_repository",
    "source_commit",
    "artifact_sha256",
}


def _enabled(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def admission_required() -> bool:
    explicit = os.environ.get("SEVERINO_HQ_REQUIRE_PLUGIN_ADMISSION")
    if explicit is not None:
        return _enabled(explicit)
    return not _enabled(os.environ.get("DJANGO_DEBUG"))


def _fail(message: str) -> NoReturn:
    raise ImproperlyConfigured(f"Plugin admission failed: {message}")


def _require(digest: Any, pattern: re.Pattern[str], message: str) -> None:
    """A field that must be a hex digest of exactly the right shape."""

    if not isinstance(digest, str) or not pattern.fullmatch(digest):
        _fail(message)


def _load_lock() -> list[dict[str, Any]]:
    lock_path = os.environ.get("SEVERINO_HQ_PLUGIN_LOCK", "").strip()
    if not lock_path:
        _fail("SEVERINO_HQ_PLUGIN_LOCK is required")
    try:
        document = json.loads(Path(lock_path).read_text())
    except (OSError, json.JSONDecodeError) as error:
        _fail(f"cannot read lock {lock_path!r}")
        raise AssertionError from error
    if not isinstance(document, dict) or set(document) != {
        "schema_version",
        "host",
        "plugins",
    }:
        _fail("lock envelope is not canonical")
    if document["schema_version"] != 1 or document["host"] != HOST:
        _fail("lock schema or host is incompatible")
    plugins = document["plugins"]
    if not isinstance(plugins, list) or not all(isinstance(item, dict) for item in plugins):
        _fail("lock plugins must be a list of objects")
    return plugins


def _admitted_id(approval: dict[str, Any], *, seen: set) -> str:
    """Check one entry on its own terms; return the plugin it names.

    Its shape first: every later line indexes fields that guarantees are present.
    """

    if set(approval) != LOCK_KEYS:
        _fail("approval fields are not canonical")
    plugin_id = approval["plugin"]
    if not isinstance(plugin_id, str) or plugin_id in seen:
        _fail("approval plugin IDs must be unique strings")
    _require(approval["artifact_sha256"], SHA256, f"{plugin_id!r} has an invalid artifact_sha256")
    _require(approval["source_commit"], COMMIT, f"{plugin_id!r} has an invalid source commit")
    return plugin_id


def _agrees_with_approval(manifest: AdmittedPlugin, approval: dict[str, Any]) -> None:
    """The running manifest must be the artifact that was approved."""

    approved = {
        "version": manifest.version,
        "distribution": manifest.distribution,
        "plugin_api_version": manifest.api_version,
        "source_repository": manifest.source_repository,
    }
    for field, value in approved.items():
        if approval[field] != value:
            _fail(f"{manifest.id!r} {field} does not match its approval")
    # And the wheel actually installed must be that version too: a manifest
    # agreeing with its approval says nothing about what pip resolved.
    try:
        installed = package_version(manifest.distribution)
    except PackageNotFoundError:
        _fail(f"distribution {manifest.distribution!r} is not installed")
    if installed != manifest.version:
        _fail(f"installed {manifest.distribution!r} version does not match")


def enforce_plugin_admission(manifests: tuple[AdmittedPlugin, ...]) -> None:
    if not manifests or not admission_required():
        return
    by_id: dict[str, dict[str, Any]] = {}
    for approval in _load_lock():
        plugin_id = _admitted_id(approval, seen=set(by_id))
        by_id[plugin_id] = approval

    # Exactly, in both directions. An approval without a plugin is a stale lock;
    # a plugin without an approval is the thing this whole path exists to refuse.
    if set(by_id) != {manifest.id for manifest in manifests}:
        _fail("lock inventory does not exactly match enabled plugins")
    for manifest in manifests:
        _agrees_with_approval(manifest, by_id[manifest.id])


def admitted_sources() -> tuple[dict[str, str], ...]:
    """Each extension's plugin, repository and commit.

    Read from the lock this image carries, already verified at startup; empty
    where the image carries none.
    """

    if not os.environ.get("SEVERINO_HQ_PLUGIN_LOCK", "").strip():
        return ()
    fields = ("plugin", "source_repository", "source_commit")
    return tuple({field: str(approval.get(field, "")) for field in fields} for approval in _load_lock())
