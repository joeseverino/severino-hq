"""Reading GitHub's public API: no credential, a short timeout, plain errors.

Shared by everything HQ reads about public GitHub data from the web process
(Watching, the release behind a running build). A credentialed read is the
controller's (``control_plane.provider_adapters.github_app``), never this.
"""

import json
from typing import Annotated, Any
from urllib.parse import urlparse

from pydantic import Field

from .http_read import UNREACHABLE, fetch
from .reasons import Checked, Reason
lazy from .entity_links import https_url

API = "https://api.github.com"
TIMEOUT_SECONDS = 10
JSON = "application/vnd.github+json"
# A release list or an advisory page is well under this.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class GitHubReadError(Exception):
    """GitHub could not be read, in words a person can act on."""


def get(path: str, *, accept: str = JSON, missing_ok: bool = False) -> Any:
    """``path`` from GitHub's API. A redirect is followed, as GitHub answers
    for a renamed repository."""

    headers = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}
    try:
        response, body = fetch(
            "GET",
            f"{API}{path}",
            headers=headers,
            timeout=TIMEOUT_SECONDS,
            limit=MAX_RESPONSE_BYTES,
            follow_redirects=True,
        )
    except UNREACHABLE as exc:
        raise GitHubReadError(f"Could not reach GitHub: {exc}") from exc
    status = response.status_code
    if missing_ok and status == 404:
        return None
    if status in (403, 429) and response.headers.get("X-RateLimit-Remaining") == "0":
        raise GitHubReadError(
            "GitHub's hourly limit for anonymous reads is spent. The last read stays until it resets."
        )
    if not response.is_success:
        raise GitHubReadError(f"GitHub API returned HTTP {status}.")
    if len(body) > MAX_RESPONSE_BYTES:
        raise GitHubReadError("GitHub answered with more than HQ reads.")
    try:
        return json.loads(body)
    except ValueError as exc:
        raise GitHubReadError("GitHub answered with something other than JSON.") from exc


def github_repository(repository_url: str) -> tuple[str, str] | None:
    """``(owner, repository)`` when the URL names a GitHub repository, else None."""

    parsed = urlparse(https_url(repository_url))
    parts = [part for part in parsed.path.split("/") if part]
    if parsed.hostname not in {"github.com", "www.github.com"} or len(parts) != 2:
        return None
    owner, repository = parts[0], parts[1].removesuffix(".git")
    return (owner, repository) if owner and repository else None


def repository_key(repository: str) -> str:
    """How HQ compares repositories: ``owner/name``, lower-cased, as GitHub does.

    Takes a repository's URL or its ``owner/name``. A URL that names no GitHub
    repository has no key.
    """

    if "://" not in repository:
        return repository.strip().lower()
    parts = github_repository(repository)
    return "/".join(parts).lower() if parts else ""


def _repository_url(value: str) -> str:
    value = value.strip().removesuffix("/")
    if value and github_repository(value) is None:
        raise ValueError
    return value


# A field holding a GitHub repository's URL, or blank: its schema says the
# owner and repository names GitHub gives, which ``_repository_url`` reads.
GitHubRepositoryURL = Annotated[
    str,
    Field(pattern=r"^(?:https://(?:www\.)?github\.com/[A-Za-z0-9-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*/?)?$"),
    Checked(
        _repository_url,
        Reason("github_repository", "must be a GitHub repository, such as https://github.com/owner/repository"),
    ),
]
