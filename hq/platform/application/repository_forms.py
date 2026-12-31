"""A change a repository's own workflow writes, started from the form its file declares.

A workflow whose file's name ends ``.hq.yml`` is offered as a form of its
inputs (``RepositoryRecord.forms``): its words, choices and defaults are the
file's, and HQ knows none of what they mean. Sending it has the controller
start that workflow on a branch of HQ's own, and, once the run passed, take the
one commit it wrote as a pull request (``controller/providers/github_workflow.go``).
Once that commit's checks pass, HQ merges it, and it reaches a server as any
other merge does. docs/Deployment.md, "Forms from git".

Its security properties:

- What runs is the workflow as the default branch holds it, since the branch
  it runs on starts at that branch's head, and only one whose name ends ``.hq.yml``.
- The merge only lands the one commit the run made, which the controller took
  whole and refused where it changes anything under ``.github/``.
- Whoever sent it may still do so as each later step is asked
  (``capability_policy.permit``). An agent's form waits for a person every time.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Annotated, Any, Final

from django import forms
from django.db import transaction
from django.utils.crypto import get_random_string
from django.utils.text import slugify
from pydantic import Field

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.observations.github import REPOSITORY_KIND, REPOSITORY_KINDS, WorkflowForm
from hq.domains.control_plane.provider_adapters.github import (
    FORM,
    PULL_REQUEST_KIND,
    REPOSITORY,
    WORKFLOW_KIND,
    WRITTEN_BRANCH,
    GitHubWorkflowStatus,
)
lazy from hq.platform.core.attribution import own_operation

from .action_links import Press
from .app_update_approval import passed
from .approval_subjects import Change, Declaration, every_call
from .command_fields import Describe
from .command_target import Addressed
from .effects import Effect
from .integration_specs import CapabilitySpec
from .labels import field_label, say
from .projection import projected
from .quoted import Quoted
from .record_errors import PolicyError
from .resource_operations import (
    ACTION_CAPABILITY,
    OperationAsked,
    acting_for,
    carry_on,
    declare_one,
    queue_carried,
    request_step,
)
from .security import Capability, held_now
from .sequences import one_at_a_time
from .ui import ended
lazy from .app_updates import managed_containers
lazy from .cadence import ask
lazy from .capabilities import Consented, command_spec, consent
lazy from .capability_policy import permit
lazy from .command_forms import schema_fields
lazy from .containers.running import Running
lazy from .dependency_updates import covered
lazy from .failure_causes import failing_said
lazy from .github_estate import CommitChecks, repositories, repository_for
lazy from .infrastructure import save_carried
lazy from .instance_rows import FELL, REFUSED, WAITS, Carried, Move, carried, named_by, open_rows, waits
lazy from .landings import Landing
lazy from .sequence_steps import Flow

# The workflow each is a step of (``repository_form_flow``), by its name.
WORKFLOW: Final = "form"
SEND: Final[str] = ACTION_CAPABILITY[OperationRequest.Action.WRITE]
RETRY: Final = "retry"
# The form an app's own page offers, by its file's name, and the input that holds the app's folder.
_REMOVES, _NAME = "remove-app", "name"
# The types of input a form draws, as GitHub names each, and what each is drawn from.
_DRAWN: Final[Mapping[str, Mapping[str, str]]] = {
    "string": {"type": "string"},
    "choice": {"type": "string"},
    "boolean": {"type": "boolean"},
    "number": {"type": "number"},
}
# One line, with no control character.
_LINE = r"^[^\x00-\x1f\x7f-\x9f\u2028\u2029]*$"


@dataclass(frozen=True, slots=True)
class FormValue:
    """What one input of a form is given."""

    name: Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]*$", max_length=100), Describe(api="The input.")]
    value: Annotated[
        str, Field(pattern=_LINE, max_length=1000), Describe(api="Its value as text, `true` or `false` for a boolean.")
    ]


@dataclass(frozen=True, slots=True)
class SendFormCommand:
    """The form to send, by its repository and its file, and what each of its inputs is given."""

    repository: Annotated[
        str, Field(pattern=REPOSITORY, max_length=140), Describe("As owner/name.", api="The repository that holds it.")
    ]
    form: Annotated[
        str,
        Field(pattern=FORM, max_length=100),
        Describe("Such as new-app.", api="Its file's name before `.hq.yml`, a repository's `forms` says each."),
    ]
    values: Annotated[
        tuple[FormValue, ...],
        Field(max_length=25),
        Describe(api="A value for each input. One left out takes its default."),
    ] = ()


@dataclass(frozen=True)
class RepositoryForm:
    """A form a repository offers."""

    repository: str
    said: WorkflowForm

    @property
    def name(self) -> str:
        return self.said["name"]

    @property
    def at(self) -> dict[str, str]:
        return {"repository": self.repository, "form": self.said["form"]}

    @property
    def undrawn(self) -> str:
        """Why HQ draws no form of it, "" where it does."""

        odd = next((each for each in self.said["inputs"] if each["type"] not in _DRAWN), None)
        if odd is None:
            return ""
        return say(t"HQ can't show this form: its input {Quoted(odd['name'])} has the type {Quoted(odd['type'])}.")

    @property
    def fields(self) -> dict[str, forms.Field]:
        """A field for each of its inputs, in its file's order and words; none where HQ draws no form of it."""

        if self.undrawn:
            return {}
        properties, required = dict[str, Any](), list[str]()
        for each in self.said["inputs"]:
            name, default = each["name"], each["default"]
            said: dict[str, Any] = {**_DRAWN[each["type"]], "description": each["description"]}
            if each["type"] == "boolean":
                # Its box always says one or the other, so it is never left out.
                properties[name] = {**said, "default": default == "true"}
                continue
            said |= {"enum": each["options"]} if each["type"] == "choice" else {"maxLength": 1000}
            properties[name] = said | ({"default": default} if default else {})
            if each["required"]:
                required.append(name)
        return schema_fields({"properties": properties, "required": required})

    def taken(self, given: Mapping[str, str]) -> dict[str, str]:
        """What the workflow is started with for ``given``, refused as the form itself refuses it."""

        fields = self.fields
        if stray := next((name for name in given if name not in fields), None):
            raise PolicyError("This form has no such input.", details={stray: ["Unknown input"]})
        asked = forms.Form({each["name"]: each["default"] for each in self.said["inputs"]} | dict(given))
        asked.fields |= fields
        for name, wrong in asked.errors.items():
            raise PolicyError("A value on this form is wrong.", details={name: [str(wrong[0])]})
        return texts(asked.cleaned_data)

    def flow(self, values: Mapping[str, str], branch: str = "") -> Flow:
        """The time through its workflow ``values`` go, one at a time for each subject, writing on ``branch``."""

        subject = slugify(values.get(_NAME, ""))
        moves = tuple(Move(what=what, after=said, field=True) for what, said in self.shown(values).items())
        carries = Carried(names={**self.at, "title": self.title(values), "branch": branch}, moves=moves)
        return Flow(WORKFLOW, "/".join(filter(None, (*self.at.values(), subject))), carries)

    def shown(self, values: Mapping[str, str]) -> dict[str, str]:
        """What a person reads ``values`` as, each by its label."""

        ticks = {each["name"] for each in self.said["inputs"] if each["type"] == "boolean"}
        said = {
            name: ("Yes" if value == "true" else "No") if name in ticks else value for name, value in values.items()
        }
        return {field_label(name): value for name, value in said.items() if value}

    def title(self, values: Mapping[str, str]) -> str:
        """What sending it with ``values`` is called: by the input that names its subject, where it has one."""

        return ": ".join(filter(None, (self.name, values.get(_NAME, ""))))[:200]


def texts(cleaned: Mapping[str, Any]) -> dict[str, str]:
    """Each value of a form as GitHub takes it, but for a number left empty."""

    return {
        name: str(value).lower() if isinstance(value, bool) else str(value)
        for name, value in cleaned.items()
        if value is not None
    }


@projected
def repository_forms() -> tuple[RepositoryForm, ...]:
    """Each form the repositories HQ may change offer."""

    may = {name.lower() for name in covered()}
    return tuple(
        RepositoryForm(name, each)
        for name, repository in sorted(repositories().items())
        if name.lower() in may
        for each in repository.record.forms or ()
    )


def form_named(named: Mapping[str, Any]) -> RepositoryForm | None:
    return next((each for each in repository_forms() if named.items() >= each.at.items()), None)


def _press(form: RepositoryForm, **given: str) -> Press:
    return Press(SEND, form.at, given, intent=form.name)


def form_presses() -> tuple[Press, ...]:
    """The press of each form, but those an app's own page offers."""

    return tuple(_press(each) for each in repository_forms() if each.said["form"] != _REMOVES)


def app_presses(container: Running | None) -> tuple[Press, ...]:
    """The press that removes the app ``container`` runs, where the repository that holds it offers that."""

    held = next((managed for item, managed in managed_containers() if item.running == container), None)
    if held is None:
        return ()
    at = {"repository": held.repository, "form": _REMOVES}
    return tuple(_press(each, **{_NAME: held.app}) for each in repository_forms() if each.at == at)


def again(form: RepositoryForm, values: Mapping[str, str]) -> Press:
    """The press that opens ``form`` holding ``values``."""

    # Its address names the form already.
    given = {name: value for name, value in values.items() if name not in form.at}
    return Press(SEND, form.at, given, variant=RETRY)


def _change(command: SendFormCommand | None, form: RepositoryForm) -> Change | None:
    if form.undrawn:
        raise PolicyError("One of its inputs has a type HQ can't show.", details={"input": [form.undrawn]})
    if command is None:
        return None
    values = form.taken(_given(command))
    flow = form.flow(values)
    one_at_a_time(WORKFLOW, flow.key)
    return Change(
        kind=REPOSITORY_KIND,
        key=form.repository,
        before={},
        after=form.shown(values),
        label=f"{form.repository} · .github/workflows/{form.said['form']}.hq.yml",
        read={"name": form.title(values)},
        declares=(Declaration(spec=_spec(form, values), kind=WORKFLOW_KIND, anchors=True),),
        again=True,
        flow=flow,
    )


def _given(command: SendFormCommand) -> dict[str, str]:
    return {each.name: each.value.strip() for each in command.values}


def _spec(form: RepositoryForm, values: Mapping[str, str]) -> dict[str, str]:
    branch = f"{WRITTEN_BRANCH}{form.said['form']}-{get_random_string(12).lower()}"
    return {**form.at, "branch": branch, "title": form.title(values)}


@transaction.atomic
def send_form(command: SendFormCommand, *, consented: Consented, current: RepositoryForm) -> OperationAsked:
    """Have the controller start the form's workflow with what it is given."""

    values = current.taken(_given(command))
    spec = _spec(current, values)
    flow = current.flow(values, spec["branch"])
    # Its last try, whose checks failed, is what this one takes the place of.
    last = open_rows().get(WORKFLOW, {}).get(flow.key)
    record, _ = declare_one(WORKFLOW_KIND, spec, partial(save_carried, principal=consent(consented).principal))
    carries = {"values": values, "run": 0, "drops": carried(last).names["branch"] if last is not None else ""}
    return request_step(record, OperationRequest.Action.WRITE, consented=consented, flow=flow, carries=carries)


def landing(work: OperationRequest) -> Landing:
    """What a form's change says in git: each value it was sent with."""

    return Landing(carried(work.instance).moves if work.instance is not None else ())


def status_of(work: OperationRequest | None) -> GitHubWorkflowStatus:
    said = ((work.result or {}).get("status") or {}) if work is not None else {}
    return GitHubWorkflowStatus.model_validate(said)


def written(work: OperationRequest) -> dict[str, Any]:
    """What a write that ended waits for: its run, or, once its pull request is open, that one's checks."""

    if work.state != OperationRequest.State.SUCCEEDED:
        return {}
    if not status_of(work).number:
        # What only deleted a failed run's branch goes on to nothing.
        return {} if (work.input or {}).get("run") else {WAITS: "Waits for its workflow"}
    ask(reads=REPOSITORY_KINDS, subject=named_by(work).get("repository", ""))
    return {WAITS: "Waits for its checks"}


def forms_due(kinds: Collection[str], **_: Any) -> None:
    """Take each form on whose run ended, or whose pull request's checks did,
    once a reading of the repositories is stored, as whoever sent it."""

    if not {*kinds} & {*REPOSITORY_KINDS}:
        return
    for row in open_rows().get(WORKFLOW, {}).values():
        work = next(iter(row.runs), None)
        if work is not None and work.action == OperationRequest.Action.WRITE and waits(work):
            carry_on(work, _merge if status_of(work).number else _propose)


def _propose(work: OperationRequest) -> dict[str, Any]:
    """Have what the run of ``work`` wrote opened as a pull request, or say why there is none."""

    named, started = named_by(work), status_of(work).run
    repository = repository_for(named["repository"])
    run = next((each for each in (repository.runs if repository else ()) if each.id == started), None)
    if run is None or run.status != "completed":
        return {}
    said: dict[str, Any] = {}
    if run.conclusion != "success":
        # The controller deletes its branch, which holds nothing to take.
        why = failing_said([*run.failures], run.failures)[1]
        said = {REFUSED: ended(why or "The workflow failed without saying why"), FELL: True}
    spec = {name: named[name] for name in ("repository", "form", "branch", "title")}
    return said | _next(
        work, OperationRequest.Action.WRITE, WORKFLOW_KIND, spec, {"values": {}, "run": started, "drops": ""}
    )


def _merge(work: OperationRequest) -> dict[str, Any]:
    """Merge the commit HQ took once its checks passed, those run again after a failure too."""

    named, said = named_by(work), status_of(work)
    repository = repository_for(named["repository"])
    pulls = repository.pull_requests if repository is not None else ()
    pull = next((each for each in pulls if each.branch == named["branch"]), None)
    found = (pull.head, CommitChecks.of(pull)) if pull is not None else None
    if not passed(found, head=said.committed, repository=repository, since=work.completed_at):
        return {}
    spec = {"repository": named["repository"], "number": said.number, "head_sha": said.committed}
    return _next(work, OperationRequest.Action.MERGE, PULL_REQUEST_KIND, spec, {"head_sha": said.committed})


def _next(
    work: OperationRequest, action: OperationRequest.Action, kind: str, spec: dict[str, Any], carries: dict[str, Any]
) -> dict[str, Any]:
    """Queue the step after ``work``, once, as whoever sent its form."""

    acting = acting_for(work)
    permit(command_spec(SEND), held_now(acting))
    with own_operation(work, operation=SEND, principal=acting):
        record, _ = declare_one(kind, spec, partial(save_carried, principal=acting))
    flow = Flow(WORKFLOW, work.instance.key) if work.instance is not None else None
    once = f"form:{work.pk}"
    queued = queue_carried(record, action, asked=work, once=once, carries=carries, flow=flow, called=SEND)
    return {str(action): str(queued.pk)}


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            SEND,
            "Start a workflow a repository offers as a form: it writes a change, and HQ merges it once its checks pass.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            SendFormCommand,
            send_form,
            addressed=Addressed(find=form_named, missing="No repository offers that form.", by=("repository", "form")),
            change=_change,
            waits=every_call,
            label="Start a repository's workflow",
            verb="Start",
            variants=((RETRY, "Edit and try again"),),
            wants="start a repository's workflow",
            execution_notes=(
                "Start the workflow on a branch of HQ's own, from the default branch.",
                "Once it passes, open a pull request of the one commit it made, refused where that changes `.github/`.",
                "Once every check passes, merge that commit. A newer one stops it. A run that failed has its branch deleted.",
                "No server changes until the merge is applied.",
            ),
            tools=("github_app",),
        ),
    )
