"""What an automation worker's scan of a source's repository reports, as the bridge carries it."""

from typing import Annotated, Any, Literal, TypedDict

from pydantic import Field

from hq.platform.application.json_schemas import MESSAGE


@MESSAGE
class CommitVerification(TypedDict):
    """Whether GitHub verified the commit's signature, and the GitHub account that authored it."""

    verified: bool
    reason: Annotated[str, Field(max_length=40)]
    author: Annotated[str, Field(max_length=39)]


# What an automation worker read of a file that YAML or ansible-doc parsed, unjudged.
Parsed = Annotated[dict[str, Any] | None, Field(json_schema_extra={"x-go-type": "any"})]
# A path in the repository, a role or title, and one statement or problem.
FilePath = Annotated[str, Field(max_length=4096)]
Named = Annotated[str, Field(max_length=200)]
Statements = Annotated[list[Annotated[str, Field(max_length=500)]], Field(max_length=50)]


@MESSAGE
class ScannedRole(TypedDict):
    """A role a playbook's plays list, and its main entry point's argument spec as ansible-doc read it."""

    role: Named
    argument_spec: Parsed
    """Null when the role declares none or could not be found."""


@MESSAGE
class ScannedProcedure(TypedDict):
    """One sidecar and the playbook of the same name beside it: the sidecar as parsed, the play's title and assertions,
    each role's argument spec, the files the play pulls in, and what could not be read.
    """

    sidecar: FilePath
    playbook: FilePath
    declaration: Parsed
    """The sidecar as YAML read it, unjudged; null when it could not be read."""
    title: Named
    roles: Annotated[list[ScannedRole], Field(max_length=20)]
    pulled_in: Annotated[list[FilePath], Field(max_length=10000)]
    """Each file an import, an include, vars_files or a role written out by name brings into its plays, and each
    file of those roles."""
    preconditions: Statements
    verification: Statements
    problems: Annotated[list[Annotated[str, Field(max_length=500)]], Field(max_length=20)]


@MESSAGE
class ScannedFile(TypedDict):
    """A file of the repository, by its path and the git object id that names its content."""

    path: FilePath
    object: Annotated[str, Field(max_length=64)]


@MESSAGE
class UnpinnedPath(TypedDict):
    """A path Ansible would read beyond a playbook and its roles: a configuration, plugins or shared variables."""

    path: FilePath
    kind: Literal["config", "plugins", "variables"]


@MESSAGE
class RunnerReach(TypedDict):
    """One login the automation worker has: the machine it reaches, by its name in HQ, and the privilege profile the
    login is. Never its address, user or key.
    """

    machine: Annotated[str, Field(max_length=253)]
    profile: Annotated[str, Field(max_length=160)]


@MESSAGE
class SourceCatalog(TypedDict):
    """The playbooks an automation source's repository declares at the tip of its default branch, as the automation
    worker read them without running any: HQ stores it as a scan result and judges it.
    """

    repository: Annotated[str, Field(max_length=140)]
    """The repository read, owner/name, as the host's configuration names it."""
    branch: Named
    revision: Annotated[str, Field(max_length=40)]
    verification: CommitVerification
    procedures: Annotated[list[ScannedProcedure], Field(max_length=200)]
    files: Annotated[list[ScannedFile], Field(max_length=10000)]
    unpinned: Annotated[list[UnpinnedPath], Field(max_length=10000)]
    reaches: Annotated[list[RunnerReach], Field(max_length=1000)]
