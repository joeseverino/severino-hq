"""The install pages' own steps, for one image.

``IMAGE`` prints those that install HQ, as a release's text carries them.
``IMAGE --way WAY --step N`` prints step N's commands alone from the page of that
way in, which the install's walk runs (deploy/ansible/molecule/install). Both are
read from the page a person follows, so neither can say another command.
"""

import argparse
import re
import sys
from pathlib import Path

DOCS = Path(__file__).resolve().parents[2] / "docs"
# Each way in to HQ, by its page.
PAGES = {"tailscale": "Install.md", "network": "Install-Without-Tailscale.md", "template": "Lab-Template.md"}
IMAGE = re.compile(r"(?P<name>ghcr\.io/(?P<source>[a-z0-9._-]+/[a-z0-9._-]+))@sha256:(?P<digest>[0-9a-f]{64})")
# The steps that name the image: the one that checks and copies the installer,
# which the other page sends its reader to a release for, and the one that runs it.
STEPS = (("tailscale", 1), ("tailscale", 2), ("network", 2))
_STEP = re.compile(r"^## (\d+)\. (.+)$", re.MULTILINE)
_COMMANDS = re.compile(r"^```sh\n(.*?)^```$", re.MULTILINE | re.DOTALL)
_WRITTEN = "joeseverino/severino-hq"


def steps(way: str, image: str, repository: str) -> dict[int, tuple[str, str]]:
    """Each step's title and commands on the page of ``way``, for ``image`` of ``repository``."""

    named = IMAGE.fullmatch(image)
    if named is None or named["source"] != repository.lower():
        raise ValueError(f"{image} is not {repository}'s public image by its digest")
    found = {}
    page = (DOCS / PAGES[way]).read_text(encoding="utf-8")
    headings = [*_STEP.finditer(page)]
    for heading, after in zip(headings, [*headings[1:], None], strict=True):
        section = page[heading.end() : after.start() if after else len(page)].split("\n## ", 1)[0]
        commands = "".join(_COMMANDS.findall(section))
        commands = commands.replace(f"ghcr.io/{_WRITTEN}", named["name"]).replace(_WRITTEN, repository)
        found[int(heading[1])] = (heading[2], commands.replace("sha256:DIGEST", f"sha256:{named['digest']}"))
    if any("sha256:" + named["digest"] not in found[step][1] for at, step in STEPS if at == way):
        raise ValueError(f"docs/{PAGES[way]}'s steps do not name the image")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m tools.pipeline.install_blocks")
    parser.add_argument("image", help="the public image, by its digest")
    parser.add_argument("--repository", default=_WRITTEN, help="the repository whose workflow signed it")
    parser.add_argument("--way", choices=PAGES, default="tailscale", help="the way in whose page --step reads")
    parser.add_argument("--step", type=int, help="print this step's commands alone")
    args = parser.parse_args(argv)
    try:
        found = {way: steps(way, args.image, args.repository) for way in PAGES}
    except ValueError as refused:
        print(refused, file=sys.stderr)
        return 1
    if args.step:
        print(found[args.way][args.step][1], end="")
        return 0
    guide = f"https://github.com/{args.repository}/blob/main/docs"
    for way, step in STEPS:
        title, commands = found[way][step]
        said = f"{title} [without Tailscale]({guide}/{PAGES[way]}), instead" if way == "network" else title
        print(f"## {step}. {said}\n\n```sh\n{commands}```\n")
    print(
        f"[Install]({guide}/{PAGES['tailscale']}) says what the server needs first, and what each step asks and does."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
