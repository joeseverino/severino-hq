from pathlib import Path
from typing import override

from django.conf import settings

from hq.platform.core.management.derived import DerivedFileCommand
lazy from hq.platform.core import template_contract

HEAD = """# Shared UI

Each shared part's rules, as its `Part` declares them (`rules`), grouped by its
`purpose`. Written by `manage.py shared_ui_reference`
(`hq.platform.core.template_contract`), and `lint:drift-shared-ui-reference` fails
when it falls behind. What a page is made of is in [Plugins](Plugins.md#shared-ui-contract),
and the rules that hold across parts in [Design](Design.md).

"""


def shared_ui_doc() -> Path:
    return Path(settings.BASE_DIR) / "docs" / "Shared-UI.md"


class Command(DerivedFileCommand):
    help = "Write docs/Shared-UI.md from the shared parts, or --check it for drift."
    source = "the shared parts"

    @override
    def emitted(self) -> dict[Path, str]:
        return {shared_ui_doc(): HEAD + template_contract.rules()}
