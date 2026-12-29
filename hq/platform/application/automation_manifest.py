"""What a playbook's sidecar declares of it, and the names no input of one may have.

What each term holds and why: docs/Architecture.md, "Adopted playbooks".
"""

import glob
import re
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Annotated, Literal, Self, get_args

from pydantic import ConfigDict, Field, StringConstraints, model_validator

from hq.domains.control_plane.names import is_hostname, normalized_hostname
from hq.platform.application.command_fields import Choices
from hq.platform.application.contracts import DOTTED_NAME, Closed, Effect
from hq.platform.application.describe import Describe
from hq.platform.application.non_empty import NonEmpty, RequiredText
from hq.platform.application.quoted import Quoted
from hq.platform.application.reasons import Checked, Reason, checked

# An hour: a procedure that needs longer is more than one procedure, and a
# stalled run holds what it acts on no longer than this.
LONGEST_TIMEOUT_SECONDS = 3600

# Names that choose what runs, where, as whom or with what, in Ansible Runner's
# own spelling (``RunnerConfig`` and ``BaseConfig`` in ansible-runner 2.4.3)
# and Ansible's, compared without case or separators. A run's playbook,
# inventory and connection come from the playbook as adopted and HQ's facts,
# so an input by one of these names is refused (``automation_inputs``).
EXECUTION_FIELDS = frozenset(
    {
        "become",
        "becomemethod",
        "becomeuser",
        "binary",
        "callback",
        "callbackplugin",
        "callbacks",
        "cmdline",
        "collection",
        "collections",
        "collectionspath",
        "commandline",
        "connection",
        "containerimage",
        "containeroptions",
        "containervolumemounts",
        "delegateto",
        "envvars",
        "extravars",
        "host",
        "hostpattern",
        "hosts",
        "inventory",
        "inventorypath",
        "limit",
        "module",
        "moduleargs",
        "passwords",
        "playbook",
        "playbookpath",
        "privatedatadir",
        "processisolation",
        "processisolationexecutable",
        "projectdir",
        "rolespath",
        "skiptags",
        "sshargs",
        "sshcommonargs",
        "sshextraargs",
        "sshkey",
        "sshoptions",
        "tags",
        "vaultpassword",
        "vaultpasswordfile",
    }
)

# A full commit: an abbreviation can come to name a second commit.
REVISION = r"^[0-9a-f]{40}$"

# A playbook's path inside the reviewed commit, in one spelling: relative,
# each part starting with a letter, digit or underscore (so no `.` or `..`
# part, no empty one, and nothing ansible-playbook reads as an option), and a
# YAML file. Which repository holds the project is the host's own
# configuration, never a sidecar's.
PLAYBOOK = r"^(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*\.yml$"
PLAYBOOK_LONGEST = 200

# A path pattern as GitHub Actions' ``on.push.paths`` writes one: a glob of
# the repository's relative paths, ``**`` crossing directories, and a leading
# ``!`` leaving out what an earlier pattern took.
PATH_PATTERN = r"^!?[^!/\s][^\s]*$"


@lru_cache
def _matcher(pattern: str) -> re.Pattern[str]:
    """``pattern`` as ``PurePosixPath.full_match`` reads it, compiled once for every path of a commit."""

    return re.compile(glob.translate(str(PurePosixPath(pattern)), recursive=True, include_hidden=True, seps="/"))


def selects(patterns: tuple[str, ...], path: str) -> bool:
    """Whether ``patterns`` take ``path``, a path as git writes it: the last
    pattern that matches it decides, as GitHub's ``paths`` filter does, and none leaves it out."""

    for pattern in reversed(patterns):
        if _matcher(pattern.removeprefix("!")).match(path):
            return not pattern.startswith("!")
    return False


_HOST_NAMES = Reason("host_names", "must each be a host name in HQ's spelling, lowercase with no trailing dot")
_READ_PRIVILEGE = Reason("read_privilege", "is a read, which takes no privilege")
_INVESTIGATION_READ = Reason("investigation_read", "must be read-only to investigate a finding")


def host_names(names: tuple[str, ...]) -> tuple[str, ...]:
    """``names`` as host names in HQ's spelling, sorted once each; refuses any other."""

    for name in names:
        if name != normalized_hostname(name) or not is_hostname(name):
            raise _HOST_NAMES.refused()
    return sorted_unique(names)


def sorted_unique(names: tuple[str, ...]) -> tuple[str, ...]:
    """``names`` sorted, each once, so two spellings of one set compare equal."""

    return tuple(sorted(set(names)))


DottedName = Annotated[str, StringConstraints(pattern=DOTTED_NAME.pattern)]
# A finding rule's name, in the spelling every rule has (``filesystem-nearly-full``).
RuleName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=64)]
# What a playbook's author wrote (a title, a statement, an input's words),
# held as ``Quoted`` so every page shows it as written: last of a field's terms.
AUTHORED = Checked(Quoted)
Statement = Annotated[RequiredText, StringConstraints(strip_whitespace=True, max_length=500), AUTHORED]
Statements = Annotated[tuple[Statement, ...], NonEmpty()]


# The names an input may have, as its roles' argument specs and a sidecar's ``inputs`` key it.
InputName = Annotated[str, StringConstraints(pattern=r"^[a-z_][a-z0-9_]{0,63}$")]
# The input naming the commit an app update's runs apply and read.
REVISION_INPUT = "revision"

# What a playbook may do: it acts on machines, so it never only changes a record.
PlaybookEffect = Literal[Effect.READ, Effect.INFRASTRUCTURE_CHANGE, Effect.DESTRUCTIVE]
# Whether a run that stopped without a known outcome may be run again, in every page's words.
RETRY_WORDS = {
    "never": "No",
    "observe_first": "After checking the machines",
    "safe": "Yes",
}


class RunTerms(Closed):
    """What a run of a playbook is held to, as its sidecar says it and its record keeps it."""

    target_kinds: Annotated[
        tuple[DottedName, ...],
        NonEmpty(),
        Checked(sorted_unique),
        Field(title="Record types"),
        Describe(api="The record types the playbook runs against."),
    ]
    hosts: Annotated[
        tuple[str, ...],
        Checked(host_names),
        Field(title="Machines"),
        Describe(api="The machines the playbook may run on. Empty allows any machine of its record types."),
    ] = ()
    # Ansible's ``delegate_to``: each run carries these machines' logins as its profile too.
    delegates_to: Annotated[
        tuple[str, ...],
        Checked(host_names),
        Field(title="Delegates to"),
        Describe(api="Other machines its tasks may be delegated to."),
    ] = ()
    effect: Annotated[
        PlaybookEffect,
        Choices((effect, effect.label) for effect in get_args(PlaybookEffect)),
        Field(title="Effect"),
        Describe(api="What running it does."),
    ]
    timeout_seconds: Annotated[
        int, Field(title="Timeout", ge=1, le=LONGEST_TIMEOUT_SECONDS), Describe(api="How many seconds a run may take.")
    ]
    recovery: Annotated[Statements, Field(title="Recovery"), Describe(api="What to do when a run fails.")]
    retry: Annotated[
        str,
        Choices(RETRY_WORDS.items()),
        Field(title="Retry"),
        Describe(api="Whether a run that did not finish may be run again."),
    ]


class ProcedureTerms(RunTerms):
    """What a playbook's sidecar says of it: where it may run, what it does,
    and how to recover from a failed run."""

    model_config = ConfigDict(frozen=True, strict=True)

    id: DottedName
    # None, or the reviewed profile a run escalates through.
    privilege: DottedName | None
    # The findings a run of it fixes, by rule: a finding of one about a
    # machine it may run on offers its Run page as a remedy. It grants nothing:
    # the run is asked for, approved and held as any other.
    fixes: Annotated[tuple[RuleName, ...], Checked(sorted_unique)] = ()
    # Read-only playbooks can offer evidence for a finding without claiming to clear it.
    investigates: Annotated[tuple[RuleName, ...], Checked(sorted_unique)] = ()
    # The kinds of reading a run of it states (``set_stats`` ``readings``), each
    # one HQ declares the words of, so whoever asks for a run knows what to read
    # back. Empty: it states its result alone.
    readings: Annotated[tuple[DottedName, ...], Checked(sorted_unique)] = ()
    # Whether HQ previews it on its hosts at each new head of its
    # repository's default branch, which a person then approves to apply
    # (``automation_heads.HEAD``), as Argo CD diffs each commit before a sync.
    previews_head: bool = False
    # Files of its repository (``selects``), as GitHub Actions'
    # ``on.push.paths`` filters a push. For a playbook that previews each head,
    # the heads it is previewed at: a commit that changes none of them is none.
    # For any other, what its run reads beyond its playbook and roles: a commit
    # that changes none of them, nor those, leaves it as adopted.
    paths: Annotated[
        tuple[Annotated[str, StringConstraints(pattern=PATH_PATTERN, max_length=PLAYBOOK_LONGEST)], ...],
        Field(max_length=100),
    ] = ("**",)

    @model_validator(mode="after")
    @checked
    def _read_needs_no_privilege(self) -> Self:
        if not self.effect.changes and self.privilege is not None:
            raise _READ_PRIVILEGE.refused()
        if self.investigates and self.effect != Effect.READ:
            raise _INVESTIGATION_READ.refused()
        return self

    def admits(self, kind: str, host: str) -> bool:
        """Whether a run may target this host of this kind."""

        return kind in self.target_kinds and (not self.hosts or host in self.hosts)
