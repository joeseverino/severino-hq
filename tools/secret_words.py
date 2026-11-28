"""The automation worker's copy of the secret words HQ declares.

The worker's image carries none of HQ, and import contracts keep each from
importing the other, so ``hq_runner/secret_words.py`` is
``hq/domains/control_plane/secret_words.py`` under a line saying so.
lint:drift-secret-words holds the copy to it; its fix mode writes it.
"""

from hq.platform.core.tests.task import usage
from tests.mise_tasks import ROOT
from tools.derived import hold

SOURCE = ROOT / "hq" / "domains" / "control_plane" / "secret_words.py"
COPY = ROOT / "hq_runner" / "secret_words.py"
GATE = "lint:drift-secret-words"


def render() -> str:
    source = SOURCE.relative_to(ROOT)
    return f"# Written by `mise run {GATE} --fix` from {source}; edit that file.\n{SOURCE.read_text(encoding='utf-8')}"


if __name__ == "__main__":
    raise SystemExit(hold(COPY, render().encode(), GATE, fix=usage().switch("fix")))
