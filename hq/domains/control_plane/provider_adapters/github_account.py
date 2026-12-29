"""A person's own GitHub account, as HQ and the controller hand it to each other:
the grant they gave HQ's GitHub App, and whom a change to git is made as."""

from typing import Annotated, Literal, TypedDict

from pydantic import Field

from hq.platform.application.describe import Describe
from hq.platform.application.json_schemas import MESSAGE
from hq.platform.application.records.fields import RecordId

from ..provider_spec import ProviderModel

ACCOUNT_KIND = "github.account"
# Where a person's grant is kept sealed, and the code GitHub gave their browser for one.
GRANT_SLOT = "github:grant"
CODE_SLOT = "github:code"
# A value sealed to the controller, which alone opens it.
type SealedText = Annotated[str, Field(pattern=r"^hq2\.")]


class GitHubAccountSpec(ProviderModel):
    """One person's GitHub account being connected to HQ or disconnected,
    which HQ declares only while the controller does it."""

    person: Annotated[RecordId, Describe(api="The person in HQ, by ID.")] = Field(title="Person")
    wants: Annotated[Literal["connect", "disconnect"], Describe(api="What is being done.")] = Field(title="Change")


def account_key(person: int) -> str:
    """The key a person's connecting is declared under, to which what they hold is sealed."""

    return f"github-account-{person}"


@MESSAGE
class AccountInput(TypedDict):
    """What connecting or ending a GitHub account works from, each sealed to the controller under the
    record's key.
    """

    code: SealedText | None
    """GitHub's code for the grant, with what proves who asked for it; null where a grant ends."""
    grant: SealedText | None
    """The grant to end; null where one is made."""


@MESSAGE
class GitHubAccount(TypedDict):
    """Who GitHub says a grant is of."""

    id: RecordId
    login: str


@MESSAGE
class GitHubGrantKept(TypedDict):
    """What one person's grant is now, handed to HQ before anything uses it."""

    person: RecordId
    was: SealedText | None
    """The grant this takes the place of, as HQ handed it out; null for a new one."""
    now: SealedText | None
    """The grant from now on; null where GitHub takes the old one no more."""
    account: GitHubAccount | None
    """Whose it is, for a new one."""


@MESSAGE
class GitHubGrantAnswer(TypedDict):
    """Whether HQ keeps the grant it was handed."""

    ok: bool
    refused: str
    """Why HQ did not keep it, in a sentence; empty where it did."""


# Why a change a person asked for or approved is merged on GitHub as HQ's App:
# HQ says the first two, and the controller finds the rest before it writes.
type GitHubAsApp = Literal["no_role", "not_connected", "ended", "no_access", "no_secret"]


@MESSAGE
class GitHubAuthor(TypedDict):
    """The person whose own decision a claimed change to git is, whom the controller merges it on GitHub as."""

    person: RecordId
    login: str
    """Their GitHub login; empty where they have connected none."""
    grant: SealedText | None
    """Their grant, sealed to the controller under their record's key; null where withheld says why."""
    withheld: GitHubAsApp | None


@MESSAGE
class GitHubMadeAs(TypedDict):
    """Whom a change to git was merged on GitHub as."""

    login: str
    """The person's login; empty for HQ's App."""
    because: GitHubAsApp | None
    """Why it was the App though a person decided it; null where it was the person, or nobody decided it."""
