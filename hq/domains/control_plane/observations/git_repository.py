"""What HQ's site pages read of a repository, whichever git host keeps it."""

from typing import NotRequired, TypedDict

from .caddy import CaddyFault, CaddyFiles, CaddySite
from .contract import Instant, ObservationRecord, Stamp


class HeadCommit(TypedDict, total=False):
    sha: str
    message: str
    author: str
    date: Instant
    url: str


class CaddyFolder(TypedDict):
    """A folder ``reverse-proxy/<server>/`` of the default branch: the Caddy of the machine it is named for."""

    server: str
    files: CaddyFiles
    """The git blob of each of its two files."""
    snippets: list[str]
    """Each snippet of its Caddyfile a site's line can import."""
    certificates: NotRequired[dict[str, str]]
    """The certificate file each of them serves a site with, as its Caddyfile names it: none for one that names no
    file (``tls internal``), and ``{args[0]}`` in it where each site has its own."""
    sites: list[CaddySite]
    fault: CaddyFault | None
    """Why its files could not be read; null where they were."""


class GitRepositoryRecord(ObservationRecord):
    connection_ref: str
    repository: str
    url: str = ""
    default_branch: str = ""
    head: HeadCommit = {}
    # Each server whose Caddy takes its sites from it; None where they were not read.
    caddy_folders: list[CaddyFolder] | None = None
    read_at: Stamp = None
