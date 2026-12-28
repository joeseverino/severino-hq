"""Assemble the build context for an image carrying the pinned extensions.

Each package at the pinned commit is paired with the wheel built from it, and
the lock names both: the enabled plugin list is derived from it, so the image
runs exactly what the commit holds. ``--candidate`` stages wheels of a local
checkout, which no commit names, for an image that is only run here.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tomllib
from pathlib import Path

from tools.pipeline.pinned_extensions import CHECKOUT, packages, pinned, retired
from tools.pipeline.plugin_identity import identity, manifest_file, required_api

HOST = "severino-hq"


def sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def distribution_of(wheel: Path) -> str:
    return wheel.name.split("-")[0].replace("_", "-")


def reference_of(distribution: str) -> str:
    """The manifest reference an extension's distribution declares."""
    return f"{distribution.replace('-', '_')}.plugin:plugin"


def stage(wheels: list[Path], out: Path) -> list[str]:
    """Copy the wheels into the build context; their ``<sha256>  <name>`` lines."""
    out.mkdir(parents=True, exist_ok=True)
    for stale in out.glob("*.whl"):
        stale.unlink()
    for wheel in wheels:
        shutil.copy2(wheel, out / wheel.name)
    return [f"{sha256(wheel)}  {wheel.name}" for wheel in wheels]


def emit(out: Path, references: str, digests: list[str]) -> None:
    """Write the build arguments beside the wheels, not to step outputs.

    A step's env block is printed in its public log, and these name every
    extension, its version and its digest.
    """
    (out / "references").write_text(references + "\n")
    (out / "digests").write_text("\n".join(digests) + "\n")


def compose(checkout: Path, repository: str, commit: str, wheels: Path, out: Path) -> int:
    """Stage every package of ``checkout`` by its wheel in ``wheels``, locked to ``commit``."""
    built = {distribution_of(wheel): wheel for wheel in wheels.glob("*.whl")}
    declared = {package: identity(package, repository) for package in packages(checkout)}
    if sorted(built) != sorted(each["distribution"] for each in declared.values()):
        print(f"the wheels built are not one per package: {sorted(built)}", file=sys.stderr)
        return 1
    plugins = [
        {
            "plugin": each["plugin-id"],
            "version": tomllib.loads((package / "pyproject.toml").read_text())["project"]["version"],
            "distribution": each["distribution"],
            "plugin_api_version": required_api(manifest_file(package).read_text()),
            "source_repository": repository,
            "source_commit": commit,
            "artifact_sha256": sha256(built[each["distribution"]]),
        }
        for package, each in sorted(declared.items(), key=lambda found: found[1]["plugin-id"])
    ]
    digests = stage([built[plugin["distribution"]] for plugin in plugins], out)
    # One set under two names: HQ's admission reads the first, a deploy the second (controller/host/extensions.go).
    envelope = {"schema_version": 1, "host": HOST}
    (out / "plugin-lock.json").write_text(json.dumps({**envelope, "plugins": plugins}) + "\n")
    extensions = [{"extension" if key == "plugin" else key: value for key, value in each.items()} for each in plugins]
    (out / "extension-lock.json").write_text(json.dumps({**envelope, "extensions": extensions}) + "\n")
    # Shipped in the image, under its signature: what a deploy may drop from the release it replaces.
    (out / "plugin-retired.json").write_text(json.dumps(sorted(set(retired(checkout)))) + "\n")
    emit(out, ",".join(reference_of(plugin["distribution"]) for plugin in plugins), digests)
    print(f"composition staged: {len(plugins)} extensions")
    return 0


def compose_candidate(wheels: list[Path], out: Path) -> int:
    """Stage wheels for a verify-only image: no lock, so it can never be admitted."""
    distributions = sorted(distribution_of(wheel) for wheel in wheels)
    if len(set(distributions)) != len(distributions):
        print("a distribution appears more than once in the candidate", file=sys.stderr)
        return 1
    for lock in ("plugin-lock.json", "extension-lock.json"):
        (out / lock).unlink(missing_ok=True)
    digests = stage(wheels, out)
    references = ",".join(reference_of(distribution) for distribution in distributions)
    emit(out, references, digests)
    print("candidate staged")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheels", type=Path, help="the wheels built from the pinned packages, a directory")
    parser.add_argument("--wheel", action="append", default=[], type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument(
        "--candidate",
        action="store_true",
        help="stage each --wheel for an image only run here; writes no lock",
    )
    args = parser.parse_args(argv)
    if args.candidate != bool(args.wheel) or args.candidate == bool(args.wheels):
        parser.error("give --wheels DIR, or --candidate with each --wheel")
    if args.candidate:
        return compose_candidate(args.wheel, args.out)
    return compose(CHECKOUT, os.environ.get("EXTENSIONS_REPOSITORY", ""), pinned(), args.wheels, args.out)


if __name__ == "__main__":
    raise SystemExit(main())
