"""The GitHub App permission names HQ declares, written from the controller's
typed GitHub schema.

The image carries none of the controller's source, so
``hq/domains/control_plane/github_permissions.py`` lists the members of the
generated ``AppPermissions`` (GitHub's ``app-permissions`` with the overlay's
corrections). lint:drift-github-permissions holds the list to it; its fix mode
writes it.
"""

import re

from tests.mise_tasks import ROOT
from tools.derived import hold
from tools.task import usage

SOURCE = ROOT / "controller" / "providers" / "githubapi" / "github.gen.go"
WRITTEN = ROOT / "hq" / "domains" / "control_plane" / "github_permissions.py"
GATE = "lint:drift-github-permissions"

_STRUCT = re.compile(r"^type AppPermissions struct \{\n(?P<members>.*?)^\}", re.MULTILINE | re.DOTALL)
_MEMBER = re.compile(r'`json:"(?P<name>[a-z0-9_]+)[,"]')


def names() -> list[str]:
    found = _STRUCT.search(SOURCE.read_text(encoding="utf-8"))
    if found is None:
        raise SystemExit(f"{SOURCE.relative_to(ROOT)} declares no AppPermissions struct")
    return sorted(_MEMBER.findall(found["members"]))


def render() -> str:
    members = "".join(f'    "{name}",\n' for name in names())
    return (
        f"# Written by `mise run {GATE} --fix` from {SOURCE.relative_to(ROOT)}.\n"
        "# Edit the GitHub slice the Go types are generated from instead.\n"
        '"""Every permission a GitHub App can be granted, by the name GitHub\'s schema\n'
        "gives it, so the bridge contract declares each as a key an installation's\n"
        'permissions are listed by."""\n'
        "\n"
        f"NAMES = (\n{members})\n"
    )


if __name__ == "__main__":
    raise SystemExit(hold(WRITTEN, render().encode(), GATE, fix=usage().switch("fix")))
