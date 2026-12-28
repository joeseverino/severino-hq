from dataclasses import replace
from typing import override

from django.urls import reverse_lazy
from django.utils.functional import cached_property
from django.utils.text import Truncator, slugify
from django.views.generic import (
    CreateView,
    DeleteView,
    TemplateView,
    UpdateView,
    View,
)
lazy from django.template.defaultfilters import linebreaksbr
lazy from django.template.loader import render_to_string

from hq.domains.docs_index.services import related_documents
from hq.domains.projects.services import hq_sections
from hq.platform.application import related
from hq.platform.application.absence import NoneHeld, Unreadable
from hq.platform.application.action_links import Press, offer, read_now
from hq.platform.application.asks import Ask, AskMixin, Standing, read_standing
from hq.platform.application.capabilities import capability_words
from hq.platform.application.dependency_updates import (
    DEPENDENCY_UPDATES,
    KIND as RUN_KIND,
    RUN_NOW,
    Updater,
    asked_at,
    last_run,
    updated_by,
)
from hq.platform.application.domains import by_repository
from hq.platform.application.entity_links import entity_link, page_url, record_link
from hq.platform.application.github_profile import KIND as PROFILE_KIND, profile
from hq.platform.application.github_public import repository_key
from hq.platform.application.labels import Listed, capfirst, dotted
from hq.platform.application.linked import Linked
from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.moments import moment, when
from hq.platform.application.page_body import Band, Empty, Section, Words
from hq.platform.application.pages import PageAction, PageBadge, PageMixin
from hq.platform.application.pieces import Partial
from hq.platform.application.quoted import Quoted
from hq.platform.application.record_pages import RecordPageMixin
from hq.platform.application.references import Kind, referenced_by_row
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.short_lists import short_list
from hq.platform.application.tables import Cell, DataTable, Fact, Field, Piece, Row
from hq.platform.application.tone import Phrase, Severity, Tone
from hq.platform.application.ui import counted
from hq.platform.application.url_query import with_query
from hq.platform.application.web_addresses import web_url
from hq.platform.application.where_it_runs import where_it_runs
from hq.platform.core import notification_table
from hq.platform.core.writes import RecordDeleteMixin, RecordFormMixin, deletes
lazy from hq.platform.application.cadence import ControllerSweepCommand
lazy from hq.platform.application.connections.setup import docs_url
lazy from hq.platform.application.dashboard import finding_rows, offered_rows
lazy from hq.platform.application.findings.derived import resolved
lazy from hq.platform.application.findings.repository import POSTURE
lazy from hq.platform.application.freshness import never_read
lazy from hq.platform.application.github_estate import check_state, repositories, repository_for
lazy from hq.platform.application.github_posture import STANDARD, features_of, posture_of, postures
lazy from hq.platform.application.linked_accounts import linked_login
lazy from hq.platform.application.notification_sources import INFRASTRUCTURE, raised, standings_of
lazy from hq.platform.application.page_reads import Remedy
lazy from hq.platform.core.models import LinkedAccount

from .models import PROJECT_CATEGORY_CHOICES, Project
from .repository_facts import rule_facts, standing_facts, updates_fact

PROJECTS_TRAIL = (("Projects", reverse_lazy("projects:list")),)


class ProjectListView(ListPageMixin, TemplateView):
    resource = "projects"
    table_empty = "No projects yet."
    page_title = "Projects"
    table_selectable = True
    table_columns = (
        Field("Name", sort="name", value=lambda row: _named(row)),  # noqa: PLW0108 - _named is defined below the class
        Field("Status", sort="status", css="key-col", value=lambda row: Cell.state(row["state"])),
        Field("Updates", value=lambda row: Cell(lines=_updates(row))),
        Field(
            "Technologies", sort="technologies_used", css="optional-col", value=lambda row: _chips(row["technologies"])
        ),
        Field("Repository", kind="status", value=lambda row: Cell(lines=_repository(row))),
    )
    table_search_placeholder = "Search projects, technology, and notes…"

    @override
    def get_page_actions(self):
        return (PageAction.of(Press("project.create"), primary=True),)

    @override
    def row(self, item):
        # GitHub's reading of the row's repository: one stored reading,
        # whatever the page size.
        repository = repository_for(item["repository_url"])
        link = entity_link(Kind.PROJECT, item["slug"])
        return {
            **item,
            "state": Project.Status(item["status"]),
            "repository": repository,
            "pushed_at": moment(item["last_push_at"]),
            "updated_by": updated_by(item["dependency_updates"], repository),
            "updates_link": replace(link, url=f"{link.url}#updates"),
        }

    @override
    def table_row(self, row, cells):
        return Row(cells, actions=tuple(filter(None, (PageAction.of(Press("project.update", row["slug"])),))))


def _named(row) -> Cell:
    """A project by its name, its slug beneath where the name does not say it."""

    link = entity_link(Kind.PROJECT, row["slug"], label=row["name"])
    slug = (Cell(row["slug"], muted=True),) if row["slug"] != slugify(row["name"]) else ()
    return replace(Cell.of(link), lines=slug)


def _updates(row) -> tuple[Cell, ...]:
    """What keeps its dependencies up to date with the updates open, in one line, and its open alerts."""

    repository, found, updater = row["repository"], [], row["updated_by"]
    if updater is not None:
        kept = Cell("Off", muted=True) if updater is Updater.NONE else Cell.toned(updater.label, updater.tone)
        if pulls := len(repository.update_pulls) if repository else 0:
            opened = Cell.of(replace(row["updates_link"], label=counted(pulls, "open update", "open updates")))
            kept = replace(kept, parts=Listed(opened))
        found.append(kept)
    if repository and repository.open_alerts:
        found.append(Cell.toned(repository.alerts_said, ""))
    return tuple(found)


def _chips(names) -> Cell:
    """Each of a project's technologies, a chip."""

    chips = [Cell.chip(name) for name in names]
    return replace(chips[0], parts=Listed(*chips[1:], join="spaced")) if chips else Cell()


# A repository HQ's GitHub App was not given.
NOT_READ_BY_APP = Unreadable("not connected")


def _repository(row) -> tuple[Cell, ...]:
    """When its repository was last pushed to, and whether its checks fail."""

    if row["pushed_at"]:
        found = [Cell("Pushed", muted=True, parts=Listed(Cell(moment=row["pushed_at"], muted=True), join="spaced"))]
    elif row["repository"]:
        found = [Cell(NoneHeld("pushes"))]
    else:
        # Nothing reads it, so it says why rather than that a read is due.
        found = [Cell(NOT_READ_BY_APP)] if row["repository_url"] else []
    if row["repository"] and row["repository"].failing:
        failed = check_state("failure")
        found.append(Cell.toned(f"Checks {failed.word.lower()}", failed.tone))
    return tuple(found)


# The fact a run is shown in, fetched again when the run is handed off.
UPDATES_REGION = "#updates-state"


def run_now_ask(slug: str, principal, asked) -> Ask | None:
    """The page's Update dependencies control, standing as the ask made at
    ``asked`` does. None for a principal the capability does not permit."""

    if offer(Press(RUN_NOW, slug), principal) is None:
        return None
    return Ask(
        capability_words(RUN_NOW),
        reverse("projects:updates_run", args=[slug]),
        standing=read_standing((RUN_KIND,), asked) if asked is not None else Standing(),
        follows="estate",
        refresh=UPDATES_REGION,
    )


class ProjectUpdatesRunView(AskMixin, View):
    """Ask for a dependency update run now, which the controller's next pass hands off."""

    capability = RUN_NOW

    @override
    def back(self) -> str:
        return page_url(Kind.PROJECT, self.kwargs["slug"])


class ProjectPage(PageMixin):
    """A page about one project, or a new one: its trail runs back to the list."""

    model = Project
    page_trail = PROJECTS_TRAIL

    @override
    def trail_label(self, record):
        return record.name


class ProjectDetailView(RecordPageMixin, TemplateView):
    resource = "projects"
    model = Project
    stored_related = ("content_items", "assets", "documentation_records", "expenses")

    @cached_property
    def repository(self):
        """GitHub's stored reading of the project's repository, when there is one."""

        return repository_for(self.record["repository_url"])

    @cached_property
    def run_asked(self):
        """When a run of the project's repository was asked for and not yet
        handed off. Only an opted-in repository's page asks."""

        if not self.record["dependency_updates"] or self.repository is None:
            return None
        return asked_at(self.record["repository_url"])

    @override
    def body(self):
        project = self.stored
        documents = related_documents(project.documentation_records.all(), about=project)
        return (
            *(self.github(self.repository) if self.repository is not None else ()),
            Section("Deployment notes", Words(project.deployment_notes)),
            Section("Security notes", Words(project.security_notes)),
            Section("Notes", Words(project.notes)),
            *related.related(
                related.writeups(project.content_items.all(), status=True),
                related.assets(project.assets.all()),
                related.expenses(project.expenses.all()),
                *documents.groups,
                related.links("Related projects", documents.projects),
                *referenced_by_row(project, principal=web_principal(self.request.user)),
            ),
        )

    def github(self, repo):
        """The repository as the GitHub App last read it: what is at its head, whether
        it passes, what production runs, then what is open. Nothing here calls GitHub."""

        run, opted_in = last_run(self.record["repository_url"]), self.record["dependency_updates"]
        pulls, unmatched = len(repo.update_pulls), len(repo.unmatched_alerts)
        read = Cell.reading(reading=repo.reading) if repo.reading.said else None
        return (
            Section(
                "GitHub",
                (
                    Band(standing_facts(repo)),
                    (
                        updates_fact(repo, self.updated_by, run, opted_in=opted_in, asked=self.run_asked),
                        *rule_facts(repo, posture_of(repo)),
                    ),
                ),
                aside=Listed(Linked(repo.name, repo.url), "private" if repo.private else None, read),
            ),
            # An alert no update answers is the other half of the question the updates are.
            Section(
                "Open updates",
                short_list("Open updates", repo.update_rows if pulls or unmatched else ()),
                id="updates",
                aside=dotted(
                    counted(pulls, "pull request", "pull requests") if pulls else "",
                    counted(unmatched, "alert with no update", "alerts with no update") if unmatched else "",
                ),
            ),
            Section("Open pull requests", short_list("Open pull requests", repo.pull_rows)),
            Section("Workflows", short_list("Workflows", repo.workflow_runs)),
        )

    @override
    def get_context_data(self, **kwargs):
        # Its state beside its name, as a service shows its reach; the category
        # leads the line of facts under it.
        state = Project.Status(self.record["status"])
        return super().get_context_data(**kwargs) | {
            "page_badges": (PageBadge(state),),
            "page_facts": self.facts(),
            "page_connection": self.repository.record.connection_ref if self.repository is not None else "",
        }

    @cached_property
    def updated_by(self) -> Updater | None:
        return updated_by(self.record["dependency_updates"], self.repository)

    def facts(self):
        """Where the project lives and runs, the head's line of facts."""

        record, repository = self.record, self.repository
        return render_to_string(
            "projects/_project_meta.html",
            {
                "project": record,
                "category": dict(PROJECT_CATEGORY_CHOICES)[record["category"]],
                # The reverse of the tie the service page makes: where it is
                # published names the service, and the service what runs it.
                "runs_on": where_it_runs(record["public_url"]),
                "address": _written_as(record["public_url"]),
                "pushed_at": moment(record["last_push_at"]),
                # The GitHub panel names the repository when it is read.
                "repository_url": "" if repository is not None else web_url(record["repository_url"]),
                "repository": _written_as(record["repository_url"]),
                "sections": hq_sections(record["repository_url"]),
            },
        )

    @override
    def get_page_title(self):
        return self.record["name"]

    @override
    def get_page_lede(self):
        """What the project is, in its own words."""

        return linebreaksbr(self.record["description"])

    @override
    def get_page_actions(self):
        record = self.record
        actions: list[PageAction | Ask | None] = []
        # Off is offered where HQ's run updates it, on only where nothing does.
        if (found := self.updated_by) is not None and (switch := {Updater.HQ: "off", Updater.NONE: "on"}.get(found)):
            actions.append(PageAction.of(Press(DEPENDENCY_UPDATES, record["slug"], variant=switch)))
        if record["dependency_updates"] and self.repository is not None:
            actions.append(run_now_ask(record["slug"], web_principal(self.request.user), self.run_asked))
        actions += [
            PageAction.of(Press("project.update", record["slug"])),
            PageAction.of(Press("project.delete", record["slug"])),
        ]
        return tuple(actions)


class ProjectCreateView(ProjectPage, RecordFormMixin, CreateView):
    page_title = "New project"


class ProjectUpdateView(ProjectPage, RecordFormMixin, UpdateView):
    page_title = "Edit project"


class ProjectDeleteView(ProjectPage, RecordDeleteMixin, DeleteView):
    page_title = "Delete project?"
    success_url = reverse_lazy("projects:list")

    @override
    def consequences(self):
        return deletes(self.object.name, "permanently. Its expenses, assets and writeups stay, unlinked.")


def _published(at) -> Cell:
    """How long ago, quiet, as words that leave the cell's sort to its value."""

    return Cell(moment=moment(at), muted=True) if moment(at) else Cell()


def _release(repo) -> Cell:
    if not (release := repo["release"]):
        return Cell()
    return Cell(
        release["tag"],
        release["url"],
        external=True,
        role="prose",
        parts=Listed(_published(release["published"]), join="spaced"),
    )


def _advisories(repo) -> Cell:
    """Its two newest advisories, each its severity, its id, what it says and
    when, then how many more there are."""

    advisories = repo["advisories"]
    lines = [
        replace(
            Cell.state(Severity.of(item.get("severity"))),
            parts=Listed(
                Cell(item["id"], item["url"], external=True),
                Cell(quoted=Truncator(item["summary"]).chars(90)),
                _published(item["published"]),
                join="spaced",
            ),
        )
        for item in advisories[:2]
    ]
    if len(advisories) > 2:
        more = Cell(f"{len(advisories) - 2} more", f"{repo['url']}/security/advisories", external=True)
        lines.append(Cell("and", muted=True, parts=Listed(more, join="spaced")))
    return Cell(lines=tuple(lines), role="prose")


def _starred(repo) -> Cell:
    description = Truncator(repo["description"]).chars(110)
    return Cell(
        repo["name"],
        repo["url"],
        external=True,
        lines=(Cell(quoted=description, muted=True),) if description else (),
    )


_STARRED_COLUMNS = (
    Field("Repository", value=_starred),
    Field("Latest release", kind="identifier", drop=2, value=_release),
    Field("Advisories", drop=1, value=_advisories),
    Field("Starred", kind="status", value=lambda repo: Cell(moment=repo["starred"], form="day")),
)


class WatchingView(PageMixin, TemplateView):
    """Your GitHub profile and what you watch there. Yours: the account your
    sign-in claims, so nobody reads a login HQ was merely told about."""

    page_title = "Starred repos"
    page_reads = ("github.profile",)

    @cached_property
    def login(self) -> str:
        return linked_login(self.request.user, LinkedAccount.Provider.GITHUB)

    @override
    def get_page_actions(self):
        if not self.login:
            return []
        return [PageAction.of(read_now(ControllerSweepCommand(kinds=(PROFILE_KIND,))))]

    @override
    def body(self):
        if not self.login:
            claim = Remedy(
                "Add your GitHub login to your sign-in", docs_url("Single-Sign-On.md", "your-github-account")
            )
            return (Empty("No GitHub account is linked to your sign-in.", remedy=claim),)
        if not (read := profile(self.login)):
            return (Empty("Not read from GitHub yet."),)
        followers, account = self._account_facts(read)
        return (
            Section("Your GitHub profile", (self._identity(read), Band(followers))),
            Section(
                "Newest starred",
                DataTable.of("Newest starred", _STARRED_COLUMNS, read["watched"]),
                aside=Cell.reading(reading=read["reading"]),
            ),
            Section("Your GitHub account", account),
        )

    def _identity(self, read) -> Piece:
        # Why the account is yours, on hover beside its name: the sign-in
        # names it, and the App installed on it says so from GitHub's side.
        tip = "\n".join(
            (
                "This is your GitHub account, according to your sign-in.",
                *(("HQ's GitHub App is installed on it.",) if self.app_repositories else ()),
            )
        )
        name = read["name"] or read["login"]
        return Piece(
            Partial.IDENTITY,
            {
                "picture": read["avatar"],
                "name": name,
                "handle": f"@{read['login']}",
                "url": read["url"],
                "badge": Phrase("Your account", Tone.GOOD),
                "tip": tip,
                "about": read["bio"],
            },
            name,
        )

    def _account_facts(self, profile) -> tuple[tuple[Fact, ...], tuple[Fact, ...]]:
        """What the account counts on GitHub, then what else its profile says."""

        tabs = (
            ("Followers", "followers", profile["followers"]),
            ("Following", "following", profile["following"]),
            ("Public repos", "repositories", profile["public_repos"]),
            ("Starred", "stars", profile["starred"]),
        )
        website, social = web_url(profile["website"]), profile["social"]
        read = (
            Listed(
                replace(record_link(item["project"]), label=item["repo"].short)
                if item["project"]
                else Linked(item["repo"].short, item["repo"].url),
                Cell("private", muted=True) if item["repo"].private else None,
                join="spaced",
            )
            for item in self.app_repositories
        )
        return (
            tuple(Fact(name, count, url=with_query(profile["url"], {"tab": tab})) for name, tab, count in tabs),
            (
                Fact("On GitHub since", Cell(moment=profile["since"], form="day")),
                Fact("Company", Quoted(profile["company"] or "")),
                Fact("Location", Quoted(profile["location"] or "")),
                Fact("Website", website and Linked(profile["website"].removeprefix("https://"), website)),
                Fact("X", f"@{social}" if social else ""),
                Fact("Open to work", "Yes, on the profile" if profile["hireable"] else "Not shown"),
                Fact("Public gists", profile["public_gists"] or None),
                Fact(
                    "HQ's GitHub App",
                    "Installed" if self.app_repositories else Cell("Reads none", muted=True),
                    (
                        f"Reading {len(self.app_repositories)} of your repositories",
                        dotted(*read, Linked("Manage on GitHub", "https://github.com/settings/installations")),
                    )
                    if self.app_repositories
                    else "No repository this account owns",
                ),
            ),
        )

    @cached_property
    def app_repositories(self):
        """The repositories this account owns that HQ's GitHub App reads: a
        second proof the account is yours, from GitHub rather than the sign-in."""

        owner = self.login.lower()
        # The HQ project each repository is, when one names it, so a row links there.
        projects = by_repository()
        return [
            {"repo": repo, "project": projects.get(repository_key(repo.name))}
            for repo in sorted(
                (repo for name, repo in repositories().items() if name.split("/", 1)[0].lower() == owner),
                key=lambda repo: repo.name,
            )
        ]


def _written_as(url: str) -> str:
    """An address as a reader names it: no scheme, no closing slash."""

    return str(url or "").removeprefix("https://").removeprefix("http://").rstrip("/")


def _visibility(repo) -> str:
    """Who can see a repository, in GitHub's word: an organization's may be internal."""

    return capfirst(repo.access.visibility if repo.access else "") or ("Private" if repo.private else "Public")


def _linked(row) -> Cell:
    """A repository's name, leading to its project where it has one."""

    subject = row["posture"].subject
    if row["project"] is not None:
        return Cell.of(replace(record_link(row["project"]), label=subject.short))
    return Cell(subject.short, web_url(subject.url), external=True)


def _checked(row) -> Cell:
    """A repository's name, over whether it is public and its meter: a
    segment per check it is held to, so one check stands in the same place
    on every row."""

    posture, subject = row["posture"], row["posture"].subject
    shown = Cell(_visibility(subject), muted=True)
    return replace(_linked(row), lines=(shown, Cell.meter(posture.results, posture.summary)))


def _access(subject) -> Cell:
    """Who can reach a repository: the people beside you, each deploy key and
    whether it can write and was used, and its Actions variables."""

    access = subject.access
    if not access:
        return Cell("Access not read", muted=True)
    others = len(access.collaborators) - 1
    reach = (
        Cell.toned(f"{counted(others, 'other person has', 'other people have')} access", "serious")
        if others > 0
        else Cell("Only you")
    )
    parts = []
    for key in access.deploy_keys:
        parts.append(Cell.toned(key.title, "", icon="lock", ink="context"))
        if not key.read_only:
            parts.append(Cell.toned("Can write", "serious"))
        parts.append(Cell(f"used {when(key.last_used)}" if key.last_used else "never used"))
    if not access.deploy_keys:
        parts.append(Cell("no deploy keys"))
    if variables := subject.variables:
        named = counted(len(variables), "Actions variable", "Actions variables")
        parts.append(Cell(f"{named}: {', '.join(variables)}"))
    return replace(reach, muted=True, parts=Listed(*(replace(part, muted=True) for part in parts)))


def _met(posture) -> Cell:
    """How many checks a repository passes of those read, over each it does not meet."""

    unmet = tuple(Cell(result.check.unmet, muted=True) for result in posture.unmet)
    return replace(Cell.toned(f"{posture.met} of {posture.measured}", posture.tone), lines=unmet, sort=str(posture.met))


_POSTURE_COLUMNS = (
    Field("Repository", kind="identifier", css="key-col", value=_checked),
    Field("Met", kind="numeric", drop=2, value=lambda row: _met(row["posture"])),
    Field("Access", drop=1, value=lambda row: _access(row["posture"].subject)),
)


def _settings(row, access) -> Cell:
    """What GitHub says of a repository that no check judges: whose actions it
    may use, and its security features by how each stands."""

    features = features_of(row["posture"].subject, access)
    lacks = "" if features else "No security features available"
    return replace(
        _linked(row).beside(str(dotted(lacks, access.actions_said))),
        lines=tuple(Cell(f"{how}: {names}", muted=True) for how, names in features),
    )


class PostureView(PageMixin, TemplateView):
    """Every repository the GitHub App reads, against the standard it is held to.

    Led by what is not met, because that is what the page is for; a check met
    everywhere is one line at the end, and a repository is one row however
    many checks there are.
    """

    page_title = "Repo rules"
    page_reads = ("github.repository",)

    @override
    def body(self):
        found = sorted(postures(), key=lambda item: (not item.unmet, item.subject.private, item.subject.name))
        if not found:
            return (Empty(never_read(self.page_reads[0])),)
        projects = by_repository()
        rows = [{"posture": item, "project": projects.get(repository_key(item.subject.name))} for item in found]
        settings = [
            (_settings(row, access),)
            for item, row in zip(found, rows, strict=True)
            if (access := item.subject.access) is not None
        ]
        results = [result for item in found for result in item.results]
        measured = {result.check.id for result in results}
        everywhere = [
            Cell(check.label)
            for check in STANDARD
            if check.id in measured and all(result.passes for result in results if result.check.id == check.id)
        ]
        return (
            self._failing(),
            Section("By repository", DataTable.of("Repositories", _POSTURE_COLUMNS, rows)),
            Section("Passing everywhere", Cell(parts=Listed(*everywhere), fit=True), folded=True),
            Section("Other settings", short_list("Other settings", settings), folded=True),
        )

    def _failing(self) -> Section | None:
        principal = web_principal(self.request.user)
        unmet = (resolved(finding, principal) for finding in raised(INFRASTRUCTURE) if finding.rule == POSTURE)
        ranked = sorted(unmet, key=lambda finding: finding.severity.rank)
        rows = offered_rows(finding_rows("standards", "Standards", ranked, standings_of(ranked)), principal)
        if not rows:
            return None
        return Section(
            "Failing",
            Piece(Partial.NOTIFICATIONS, {"items": rows, "grouped": True, "here": True}, "Failing"),
            presses=(notification_table.refresh(rows, principal, self.request.get_full_path()),),
        )
