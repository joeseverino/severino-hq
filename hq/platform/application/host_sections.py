"""Every section the host declares, each once, as an extension is by its manifest.

What is there is what a person has enabled of these: ``plugins.composition``
composes the ones that are, with the installed extensions, and every reader
takes them from ``domains``. This whole roster is read only where a section
that is off still counts (lint:imports names each place): its apps' tables,
its routes before they are filtered, and the switches themselves.
"""

from .plugins import NavigationItem, PluginIntegration
from .records.declaration import Records
from .section_declarations import (
    HOST_ORDER_MACHINERY,
    DomainDescriptor,
    Mount,
    Viewed,
    declared as _declared,
    provider as _provider,
)

# ----- Host sections ---------------------------------------------------------
#
# Grouped by what the operator is doing, not by who owns the data: everything
# in HQ is the operator's, so ownership cannot discriminate. Each group's
# purpose is ``NAVIGATION_GROUPS``.

HOST_DOMAINS: tuple[DomainDescriptor, ...] = (
    DomainDescriptor(
        id="hq.dashboard",
        label="Dashboard",
        description="The first page: what needs attention and how each part of HQ stands.",
        # The one inline entry: no group, so it renders as a bare link at the
        # head of the bar rather than a dropdown of one.
        navigation=(NavigationItem("dashboard", 0),),
        integration=PluginIntegration(
            capabilities=_provider("hq.platform.application.dashboard_specs:capabilities"),
            resources=_provider("hq.platform.application.dashboard_specs:resources"),
            connections=_provider("hq.platform.application.glance:connection_specs"),
        ),
    ),
    DomainDescriptor(
        id="hq.calendar",
        label="Calendar",
        description="Events on HQ's calendar and the dates every other domain adds, read as one agenda.",
        # Beside the dashboard until an extension places it in a group of its
        # own: the calendar is the host's, wherever it is listed.
        navigation=(NavigationItem("calendar:month", 1),),
        integration=PluginIntegration(
            capabilities=_provider("hq.domains.calendars.specs:capabilities"),
            resources=_provider("hq.domains.calendars.specs:resources"),
            calendars=_provider("hq.domains.calendars.feeds:sources"),
            findings=_declared("hq.domains.calendars.findings:RULES"),
        ),
        apps=("hq.domains.calendars",),
        mounts=(Mount("calendar/", "hq.domains.calendars.urls"),),
        swept="hq.domains.calendars.feeds:swept",
        planned=(("calendar_feeds", "hq.domains.calendars.feeds:plan"),),
    ),
    DomainDescriptor(
        id="hq.projects",
        label="Projects",
        optional=True,
        description="The projects being built, their repositories and what GitHub says of them.",
        navigation=(NavigationItem("projects:list", 100, "Projects"),),
        # No finding rule for it, deliberately. "Active work with nothing
        # written about it yet" is a shape of the portfolio, not a decision:
        # only months of work clear it, so it does not belong in the queue.
        # The number shows on the projects card as "N need output".
        integration=PluginIntegration(
            capabilities=_provider("hq.domains.projects.specs:capabilities"),
            resources=_provider("hq.domains.projects.specs:resources"),
            dashboard=_provider("hq.domains.projects.dashboard:projects"),
        ),
        apps=("hq.domains.projects",),
        mounts=(Mount("projects/", "hq.domains.projects.urls"),),
        records=Records(
            noun="project",
            resource="projects",
            model="hq.domains.projects.models:Project",
            target="slug",
            lookup="slug",
            command="hq.domains.projects.services:ProjectCommand",
            save="hq.domains.projects.services:save_project",
            repository="repository_url",
        ),
        swept="hq.domains.projects.services:swept",
        panel="hq.domains.projects.dashboard:panel",
    ),
    DomainDescriptor(
        id="hq.watching",
        label="Starred repos",
        optional=True,
        description="Repositories starred on GitHub, and what changed in them.",
        navigation=(NavigationItem("watching", 102, "Projects"),),
        integration=PluginIntegration(
            dashboard=_provider("hq.platform.application.sections:watching"),
        ),
        mounts=(Mount("watching/", "hq.domains.projects.watching_urls"),),
    ),
    DomainDescriptor(
        id="hq.repo-rules",
        label="Repo rules",
        optional=True,
        description="Each repository's settings, checked against HQ's rules.",
        navigation=(NavigationItem("repo-rules", 103, "Projects"),),
        mounts=(Mount("repo-rules/", "hq.domains.projects.repo_rules_urls"),),
    ),
    DomainDescriptor(
        id="hq.docs",
        label="Docs",
        optional=True,
        description="Pointers to the documentation of each system and project, kept by sensitivity.",
        navigation=(NavigationItem("docs_index:list", 101, "Projects"),),
        integration=PluginIntegration(
            capabilities=_provider("hq.domains.docs_index.specs:capabilities"),
            resources=_provider("hq.domains.docs_index.specs:resources"),
        ),
        # Reading a sensitive doc whole is not one: the audit log names docs too.
        permissions=("sync_documentation", "prune_documentation"),
        apps=("hq.domains.docs_index",),
        mounts=(Mount("docs/", "hq.domains.docs_index.urls"),),
        records=Records(
            noun="documentation",
            resource="documentation",
            model="hq.domains.docs_index.models:DocumentationRecord",
            target="doc_id",
            lookup="doc_id",
            command="hq.domains.docs_index.services:DocumentationCommand",
            save="hq.domains.docs_index.services:save_documentation",
            title="document",
            visible="hq.platform.application.sensitivity:safe_records",
        ),
    ),
    DomainDescriptor(
        # The id `hq.content` need not match the label. It is the registry's
        # stable key (what attribution is keyed on); the label is only what
        # an operator reads.
        id="hq.content",
        label="Writeups",
        optional=True,
        description="The writeups the public site publishes, and where each stands.",
        # The published work, and the section this group exists for. Its
        # queues and card are declared here rather than on the sibling below
        # because they count the whole registry, both halves, and a queue
        # declared twice would report its backlog twice. The whole registry
        # leads its halves: its card, its queues and every item's trail open it.
        navigation=(
            NavigationItem("content:list", 110, "Web"),
            NavigationItem("content:writeups", 110, "Web"),
        ),
        integration=PluginIntegration(
            resources=_provider("hq.domains.content.specs:resources"),
            dashboard=_provider("hq.domains.content.dashboard:content"),
            findings=_declared("hq.domains.content.findings:RULES"),
        ),
        apps=("hq.domains.content",),
        mounts=(Mount("content/", "hq.domains.content.urls"),),
        panel="hq.domains.content.dashboard:panel",
        records=Records(
            noun="content",
            resource="content",
            model="hq.domains.content.models:ContentItem",
            target="slug",
            lookup="slug",
            command="hq.domains.content.services:ContentCommand",
            save="hq.domains.content.services:save_content",
            title="writeup or page",
            variants=(
                ("create", "writeup_or_page", "Add a writeup or page"),
                ("create", "writeup", "Add a writeup"),
                ("create", "page", "Add a page"),
            ),
            # Its description is written in sentences.
        ),
    ),
    DomainDescriptor(
        id="hq.pages",
        label="Pages",
        optional=True,
        description="The public site's structural pages.",
        # The structural pages: the ones that make the site navigable rather
        # than worth visiting. Same registry, same table, different half.
        navigation=(NavigationItem("content:pages", 111, "Web"),),
    ),
    DomainDescriptor(
        id="hq.contacts",
        label="Messages",
        optional=True,
        description="The messages sent through the public site's contact form, and their review.",
        navigation=(NavigationItem("contacts:list", 112, "Web"),),
        integration=PluginIntegration(
            capabilities=_provider("hq.domains.contacts.specs:capabilities"),
            resources=_provider("hq.domains.contacts.specs:resources"),
            findings=_declared("hq.domains.contacts.findings:RULES"),
        ),
        permissions=("manage_contacts",),
        apps=("hq.domains.contacts",),
        mounts=(Mount("contacts/", "hq.domains.contacts.urls"),),
        panel="hq.domains.contacts.dashboard:panel",
    ),
    DomainDescriptor(
        id="hq.zones",
        label="Domains",
        description="The domains HQ manages and the records each holds.",
        # Under Web, not Infrastructure. Web is the public site and what it
        # publishes, and a zone is exactly that. The declarations behind it are
        # infrastructure resources and stay listed there; this is where the
        # records themselves are read and changed, which is a different job done
        # on a different day.
        navigation=(NavigationItem("zones:index", 113, "Web"),),
        integration=PluginIntegration(
            capabilities=_provider("hq.platform.application.zones:capabilities"),
            resources=_provider("hq.platform.application.zones:resources"),
        ),
        mounts=(Mount("domains/", "hq.domains.control_plane.zone_urls"),),
    ),
    DomainDescriptor(
        id="hq.analytics",
        label="Analytics",
        optional=True,
        description="What visitors asked the public site for, by each breakdown HQ records.",
        # Last in Web, because it is the section that reports on the others.
        # Reading it is what you do after publishing, not before.
        navigation=(NavigationItem("analytics:overview", 114, "Web"),),
        integration=PluginIntegration(resources=_provider("hq.domains.analytics.specs:resources")),
        apps=("hq.domains.analytics",),
        traffic="hq.domains.analytics.services:traffic_for_hosts",
        mounts=(Mount("analytics/", "hq.domains.analytics.urls"),),
    ),
    DomainDescriptor(
        id="hq.expenses",
        label="Expenses",
        optional=True,
        description="The business's expenses, and how much of each is for the business.",
        navigation=(NavigationItem("expenses:list", 120, "Business"),),
        integration=PluginIntegration(
            resources=_provider("hq.domains.expenses.specs:resources"),
            dashboard=_provider("hq.domains.expenses.dashboard:expenses"),
            findings=_declared("hq.domains.expenses.findings:RULES"),
        ),
        apps=("hq.domains.expenses",),
        mounts=(Mount("expenses/", "hq.domains.expenses.urls"),),
        records=Records(
            noun="expense",
            resource="expenses",
            model="hq.domains.expenses.models:Expense",
            target="integer",
            lookup="pk",
            command="hq.domains.expenses.services:ExpenseCommand",
            save="hq.domains.expenses.services:save_expense",
        ),
    ),
    DomainDescriptor(
        id="hq.receipts",
        label="Receipts",
        optional=True,
        description="Receipts, matched to the expense or asset each paid for.",
        navigation=(NavigationItem("receipts:list", 121, "Business"),),
        integration=PluginIntegration(
            capabilities=_provider("hq.domains.receipts.specs:capabilities"),
            resources=_provider("hq.domains.receipts.specs:resources"),
            findings=_declared("hq.domains.receipts.findings:RULES"),
        ),
        permissions=("upload_receipt",),
        apps=("hq.domains.receipts",),
        mounts=(Mount("receipts/", "hq.domains.receipts.urls"),),
        # Receipts arrive as uploads, so there is no create command.
        records=Records(
            noun="receipt",
            resource="receipts",
            model="hq.domains.receipts.models:Receipt",
            target="integer",
            lookup="pk",
            command="hq.domains.receipts.services:ReceiptMetadataCommand",
            save="hq.domains.receipts.services:update_receipt",
            create=False,
            on_delete="hq.domains.receipts.services:file_cleanup",
            wording=(
                ("update", "Change a receipt's details. The file itself does not change.", ""),
                ("delete", "Delete one receipt and its file.", ""),
            ),
            # Its match page links it to one of the expenses it may be for.
            variants=(("update", "expense", "Link to expense"), ("update", "link", "Link")),
        ),
    ),
    DomainDescriptor(
        id="hq.assets",
        label="Assets",
        optional=True,
        description="What the business owns, what it cost and what it serves.",
        navigation=(NavigationItem("assets:list", 122, "Business"),),
        integration=PluginIntegration(
            resources=_provider("hq.domains.assets.specs:resources"),
            findings=_declared("hq.domains.assets.findings:RULES"),
        ),
        apps=("hq.domains.assets",),
        mounts=(Mount("assets/", "hq.domains.assets.urls"),),
        records=Records(
            noun="asset",
            resource="assets",
            model="hq.domains.assets.models:Asset",
            target="slug",
            lookup="slug",
            command="hq.domains.assets.services:AssetCommand",
            save="hq.domains.assets.services:save_asset",
        ),
    ),
    DomainDescriptor(
        id="hq.reports",
        label="Reports",
        optional=True,
        description="The year's figures, drawn from expenses, receipts and assets.",
        navigation=(NavigationItem("reports:dashboard", 123, "Business"),),
        integration=PluginIntegration(capabilities=_provider("hq.domains.reports.specs:capabilities")),
        apps=("hq.domains.reports",),
        mounts=(Mount("reports/", "hq.domains.reports.urls"),),
    ),
    DomainDescriptor(
        id="hq.findings",
        label="Findings",
        description="What HQ finds wrong, with the evidence and a remedy.",
        # Checks, the rules every finding comes from, opens from the Findings
        # page's own action rather than an entry of its own.
        navigation=(NavigationItem("control_plane:findings", 133, "Infrastructure"),),
    ),
    DomainDescriptor(
        id="hq.topology",
        label="Map",
        description="The infrastructure as one graph: what depends on what, and the questions it answers.",
        navigation=(NavigationItem("control_plane:topology", 136, "Infrastructure"),),
        integration=PluginIntegration(resources=_provider("hq.platform.application.topology:resources")),
    ),
    DomainDescriptor(
        id="hq.services",
        label="Services",
        description="Every service by its name, and the state of its DNS, proxy and certificate.",
        # First of its group: a service is the thing an operator was actually
        # thinking of when they opened it.
        navigation=(NavigationItem("control_plane:services", 130, "Infrastructure"),),
        integration=PluginIntegration(
            capabilities=_provider("hq.platform.application.service_list:capabilities"),
            resources=_provider("hq.platform.application.service_list:resources"),
        ),
    ),
    DomainDescriptor(
        id="hq.sites",
        label="Sites",
        description="The names a machine's Caddy serves from a repository, put there and taken out.",
        integration=PluginIntegration(
            capabilities=_provider("hq.platform.application.site_loads:capabilities"),
            sequences=_provider("hq.platform.application.site_flow:sequences"),
            findings=_declared("hq.platform.application.site_flow:RULES"),
        ),
        swept="hq.platform.application.site_loads:folders_moved",
    ),
    DomainDescriptor(
        id="hq.firewalls",
        label="Firewalls",
        description="Who may open what on a machine, one path at a time, in the list its repository keeps.",
        integration=PluginIntegration(
            capabilities=_provider("hq.platform.application.firewall_change:capabilities"),
            sequences=_provider("hq.platform.application.firewall_flow:sequences"),
        ),
    ),
    DomainDescriptor(
        id="hq.forms",
        label="Forms",
        description="A change a repository's own workflow writes, started from a form its file declares.",
        integration=PluginIntegration(
            capabilities=_provider("hq.platform.application.repository_forms:capabilities"),
            sequences=_provider("hq.platform.application.repository_form_flow:sequences"),
        ),
        swept="hq.platform.application.repository_forms:forms_due",
    ),
    DomainDescriptor(
        id="hq.infrastructure",
        label="Infrastructure",
        description="How many machines, services, domains and connections you have, and what renews next.",
        # No page of its own. Its card is machines, services, domains and
        # connections at once, each figure linking to the page that lists it.
        integration=PluginIntegration(
            capabilities=_provider("hq.platform.application.github_account:capabilities"),
            dashboard=Viewed("hq.platform.application.estate:cards"),
            overview=Viewed("hq.platform.application.estate:overview"),
            calendars=_provider("hq.platform.application.calendar_sources:estate_sources"),
            resources=_provider("hq.platform.application.estate:resources"),
            sequences=_provider("hq.platform.application.certificate_renewal:sequences"),
        ),
    ),
    DomainDescriptor(
        id="hq.records",
        label="Records",
        description="Every record HQ manages: what HQ expects of each and what is live.",
        navigation=(NavigationItem("control_plane:list", 137, "Infrastructure"),),
        integration=PluginIntegration(
            capabilities=_provider("hq.platform.application.infrastructure_specs:capabilities"),
            resources=_provider("hq.platform.application.infrastructure_specs:resources"),
            # The credentials a controller manages these records with.
            connections=_provider("hq.platform.application.connections.reachable:connection_specs"),
            sequences=_provider("hq.platform.application.deploy_flow:sequences"),
        ),
        apps=("hq.domains.control_plane",),
        mounts=(Mount("infrastructure/", "hq.domains.control_plane.urls"),),
    ),
    DomainDescriptor(
        id="hq.tools",
        label="Tools",
        description="Lookups of what the outside world holds, such as public DNS.",
        navigation=(NavigationItem("control_plane:tools", 138, "Infrastructure"),),
        integration=PluginIntegration(
            capabilities=_provider("hq.platform.application.lookup:capabilities"),
            connections=_provider("hq.domains.control_plane.dns_lookup:connection_specs"),
        ),
    ),
    DomainDescriptor(
        id="hq.machines",
        label="Machines",
        description="Your machines, as the services and agents on them report them.",
        navigation=(NavigationItem("control_plane:machines", 132, "Infrastructure"),),
        integration=PluginIntegration(
            resources=_provider("hq.platform.application.machines:resources"),
            sequences=_provider("hq.platform.application.restart_flow:sequences"),
        ),
        swept="hq.platform.application.restart_flow:ask_due",
    ),
    DomainDescriptor(
        id="hq.containers",
        label="Containers",
        description="The containers each machine runs, and whether each is current and safe.",
        navigation=(NavigationItem("control_plane:containers", 131, "Infrastructure"),),
        integration=PluginIntegration(
            resources=_provider("hq.platform.application.containers.reads:resources"),
            sequences=_provider("hq.platform.application.app_update_flow:sequences"),
        ),
    ),
    DomainDescriptor(
        id="hq.tailnet",
        label="Tailnet",
        description="The private network the machines share: its policy, grants and members.",
        navigation=(NavigationItem("control_plane:tailnet", 135, "Infrastructure"),),
        integration=PluginIntegration(resources=_provider("hq.platform.application.tailnet_context:resources")),
    ),
    DomainDescriptor(
        id="hq.connections",
        label="Connections",
        description="The credentials HQ reads each system through, and what each can see.",
        # It answers "what can HQ reach at all": the question underneath every
        # other page here, and the one asked least often, because the answer
        # only changes when a credential does.
        navigation=(NavigationItem("control_plane:connections", HOST_ORDER_MACHINERY, "System"),),
        integration=PluginIntegration(
            capabilities=_provider("hq.platform.application.connections.reachable:capabilities"),
            resources=_provider("hq.platform.application.connections.reachable:resources"),
        ),
    ),
    DomainDescriptor(
        id="hq.events",
        label="Events",
        description="What providers and HQ's host told HQ happened, and the readings each made due.",
        navigation=(NavigationItem("control_plane:events", HOST_ORDER_MACHINERY + 5, "System"),),
        integration=PluginIntegration(
            resources=_provider("hq.platform.application.inbound_reads:resources"),
            sequences=_provider("hq.platform.application.inbound_flow:sequences"),
        ),
    ),
    DomainDescriptor(
        id="hq.controller",
        label="Controller",
        description="The controller on the server: whether it arrives, what it last read, and the changes waiting "
        "for it.",
        navigation=(NavigationItem("control_plane:controller", HOST_ORDER_MACHINERY + 5, "System"),),
    ),
    DomainDescriptor(
        id="hq.jobs",
        label="Runs",
        description="Every piece of work HQ runs: its own jobs and each operation it queued.",
        navigation=(NavigationItem("jobs:list", HOST_ORDER_MACHINERY + 2, "System"),),
        # A scan HQ asks for is listed with the rest of its runner's work,
        # and Adopt makes a scan result the adopted playbooks.
        integration=PluginIntegration(
            capabilities=_provider("hq.platform.application.automation_adoption:capability_specs"),
            resources=_provider("hq.platform.application.sequence_reads:resources"),
            sequences=_provider("hq.platform.application.finding_flow:sequences"),
            outbound=_provider("hq.platform.application.host_work:outbound"),
        ),
        apps=("hq.domains.jobs",),
        mounts=(Mount("jobs/", "hq.domains.jobs.urls"),),
    ),
    DomainDescriptor(
        id="hq.procedures",
        label="Playbooks",
        description="The playbooks HQ can run, and the scans of your repository you adopt them from.",
        # Beside the machines they run on: the work a playbook is, before it runs.
        navigation=(NavigationItem("control_plane:playbooks", 134, "Infrastructure"),),
        integration=PluginIntegration(
            capabilities=_provider("hq.platform.application.run_cancel:capability_specs"),
            resources=_provider("hq.platform.application.playbook_reads:resources"),
            sequences=_provider("hq.platform.application.automation_heads:sequences"),
        ),
    ),
    DomainDescriptor(
        id="hq.audit",
        label="Audit",
        description="Every security-relevant change HQ made, who asked for it and when.",
        navigation=(NavigationItem("core:audit_list", HOST_ORDER_MACHINERY + 3, "System"),),
        integration=PluginIntegration(resources=_provider("hq.platform.application.audit_specs:resources")),
        mounts=(Mount("audit/", "hq.platform.core.urls"),),
    ),
    DomainDescriptor(
        id="hq.approvals",
        label="Approvals",
        description="Changes held until an operator decides them, and the work each approval started.",
        # No page in the navigation: a held change is decided on its own
        # page, which its row in Notifications opens.
        mounts=(Mount("approvals/", "hq.domains.control_plane.approval_urls"),),
        integration=PluginIntegration(
            capabilities=_provider("hq.platform.application.held_reads:capabilities"),
            resources=_provider("hq.platform.application.held_reads:resources"),
            sequences=_provider("hq.platform.application.change_flow:sequences"),
        ),
    ),
    DomainDescriptor(
        id="hq.history",
        label="History",
        description="What happened, as dates on the calendar.",
        # No page of its own: what happened is read on the calendar, a day at
        # a time, and in full on the audit log.
        integration=PluginIntegration(calendars=_provider("hq.platform.application.calendar_sources:history_sources")),
    ),
    DomainDescriptor(
        id="hq.search",
        label="Search",
        description="One query across every domain, answered with what the reader may read.",
        # No nav item: the bar's own search field opens its page.
        integration=PluginIntegration(resources=_provider("hq.platform.application.search:resources")),
    ),
    DomainDescriptor(
        id="hq.self",
        label="HQ",
        description="How HQ itself is doing, read as its own page shows it.",
        navigation=(NavigationItem("hq_self", HOST_ORDER_MACHINERY + 1, "System"),),
        integration=PluginIntegration(
            capabilities=_provider("hq.platform.application.section_choice:capabilities"),
            resources=_provider("hq.platform.application.hq_context:resources"),
        ),
        mounts=(Mount("hq/releases/", "hq.platform.core.release_urls"),),
    ),
    DomainDescriptor(
        id="hq.errors",
        label="Errors",
        description="The unhandled errors of the requests HQ failed, each by the request id its error page printed.",
        navigation=(NavigationItem("errors:list", HOST_ORDER_MACHINERY + 5, "System"),),
        integration=PluginIntegration(resources=_provider("hq.platform.application.error_reads:resources")),
        mounts=(Mount("errors/", "hq.platform.core.error_log_urls"),),
    ),
    DomainDescriptor(
        id="hq.design",
        label="Design",
        description="Every shared part HQ draws its pages from, filled with example data.",
        navigation=(NavigationItem("design", HOST_ORDER_MACHINERY + 6, "System"),),
    ),
    DomainDescriptor(
        id="hq.agents",
        label="Agents",
        description="What each agent may do, and the brakes on it.",
        navigation=(NavigationItem("agent_policy", HOST_ORDER_MACHINERY + 4, "System"),),
        integration=PluginIntegration(capabilities=_provider("hq.platform.application.agent_access:capabilities")),
        swept="hq.platform.application.sign_in_addresses:declare_api",
        swept_as="hq.platform.application.agent_access:DECLARE",
    ),
    DomainDescriptor(
        id="hq.api",
        label="API",
        description="The routes every domain is reached through: the root, the catalogs of commands and reads, this "
        "document, and the generic form of each command and read.",
        # Beside Agents: the machine API is what an agent's token reaches.
        navigation=(NavigationItem("api_reference:reference", HOST_ORDER_MACHINERY + 5, "System"),),
        mounts=(Mount("api/docs/", "hq.platform.api.web_urls"),),
    ),
)


def host_apps() -> list[str]:
    """The Django apps the host's sections own, for ``INSTALLED_APPS``: every
    one, since a section that is off keeps its tables."""

    return list(dict.fromkeys(app for descriptor in HOST_DOMAINS for app in descriptor.apps))
