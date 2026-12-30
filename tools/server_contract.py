"""deploy/contract.json, HQ's fixed values a servers' repository relies on, written from the code that declares each.

``controller/cmd/hq-contract`` prints Go's, and Python's are read here.
"""

import json
import os
import subprocess

import django

from tests.mise_tasks import ROOT
from tools.derived import hold
from tools.task import usage
lazy from hq.config.serve import LISTENS_AT
lazy from hq.domains.control_plane import inbound_worker
lazy from hq.platform.application.routes import reverse
lazy from hq_runner.preview import PREVIEW_DIR


def contract() -> dict[str, object]:
    printed = subprocess.run(
        ["go", "run", "./controller/cmd/hq-contract"], cwd=ROOT, stdout=subprocess.PIPE, check=True
    )
    return json.loads(printed.stdout) | {
        "hq_port": LISTENS_AT[1],
        "hq_health_path": reverse("health_ready"),
        "preview_dir_variable": PREVIEW_DIR,
        "events_ca_file": inbound_worker.TLS["ca"],
        "events_senders": inbound_worker.senders()["senders"],
    }


if __name__ == "__main__":
    fix = usage().switch("fix")
    if fix:
        # The program compiles against the types the bridge contract feeds.
        subprocess.run(["go", "generate", "./..."], cwd=ROOT / "controller", check=True)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "hq.config.settings")
    django.setup()
    built = json.dumps(contract(), indent=2, sort_keys=True) + "\n"
    raise SystemExit(hold(ROOT / "deploy/contract.json", built.encode(), "lint:drift-server-contract", fix=fix))
