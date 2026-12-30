"""What the operator keeps by hand: projects, runbooks, the calendar, and what
running the homelab costs."""

from datetime import time, timedelta
from decimal import Decimal

from django.core.files.base import ContentFile
from django.utils import timezone

from hq.domains.projects.models import Project
from hq.domains.receipts.models import Receipt
from hq.platform.application.references import Kind
lazy from hq.domains.assets.models import Asset
lazy from hq.domains.calendars.feeds import store_events
lazy from hq.domains.calendars.models import Entry
lazy from hq.domains.content.models import ContentItem
lazy from hq.domains.control_plane.models import ManagedResource
lazy from hq.domains.control_plane.observations.calendar import FEED_KIND
lazy from hq.domains.control_plane.provider_adapters.calendar import SUBSCRIPTION_KIND
lazy from hq.domains.docs_index.models import DocumentationRecord
lazy from hq.domains.expenses.models import Expense
lazy from hq.platform.application.inventory import record_inventory

from .names import MACHINE
from .network import RENEWS_IN
from .work import ARCHIVED, OPTED_IN

# A one-page PDF that says what it is.
_RECEIPT = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 120]/Contents 4 0 R"
    b"/Resources<</Font<</F1 5 0 R>>>>>>endobj\n"
    b"4 0 obj<</Length 44>>stream\nBT /F1 14 Tf 20 60 Td (Example receipt) Tj ET\nendstream endobj\n"
    b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n"
)

# Name, slug, repository, public address, what it is.
PROJECTS = (
    (
        "HQ",
        "hq",
        "hq",
        "https://hq.example.com/",
        "The control panel for the homelab: every machine, service, renewal and bill in one place.",
    ),
    (
        "Photo library",
        "photo-library",
        "photo-library",
        "https://photos.example.com/",
        "Immich for the family's photos, backed up off site every night.",
    ),
    (
        "Media server",
        "media-server",
        "media-server",
        "https://streaming.example.com/",
        "Jellyfin for films and music on the TV and phones.",
    ),
    (
        "Self-hosted git",
        "self-hosted-git",
        "git-server",
        "https://git.example.com/",
        "Forgejo for private repositories, mirrored to GitHub every night.",
    ),
    (
        "Tailnet hardening",
        "tailnet-hardening",
        "homelab",
        "",
        "Homelab services reachable only over Tailscale, with tailnet lock on and least-privilege grants.",
    ),
    (
        "Offsite backups",
        "offsite-backups",
        "backups",
        "",
        "Nightly encrypted restic backup of the server's volumes to Backblaze B2, with a restore test every quarter.",
    ),
    ("Dotfiles", ARCHIVED, ARCHIVED, "", "The shell and editor settings every machine shares."),
)
# What each project is built with, where its operator wrote it down.
STACKS = {
    "hq": "Django, SQLite, Go",
    "photo-library": "Immich, PostgreSQL",
    "tailnet-hardening": "Debian, systemd, Caddy, Tailscale",
}
# Slug, title, the project it writes up, how many days ago it was published,
# its description and its tags.
WRITEUPS = (
    (
        "why-a-control-panel",
        "Why I built a control panel for my homelab",
        "hq",
        40,
        "One inventory of the homelab's hosts, routes and certificates.",
        "Django, Go",
    ),
    (
        "photos-off-the-cloud",
        "Migrating 40,000 photos to Immich",
        "photo-library",
        115,
        "Moving photos from cloud accounts to Immich, with a nightly offsite backup.",
        "Immich",
    ),
    (
        "media-server-on-the-tv",
        "Running Jellyfin for the TV",
        "media-server",
        210,
        "Jellyfin in Docker, set up so devices on the LAN discover it.",
        "Jellyfin",
    ),
    (
        "mirroring-private-git",
        "Mirroring a private git server to GitHub",
        "self-hosted-git",
        95,
        "Setting up Forgejo with a nightly mirror to GitHub.",
        "Forgejo",
    ),
    (
        "tailnet-only",
        "Exposing homelab services only over Tailscale",
        "tailnet-hardening",
        60,
        "Moving services behind Tailscale instead of opening ports to the internet.",
        "Tailscale",
    ),
    (
        "restored-backups",
        "Testing restores from offsite backups",
        "offsite-backups",
        25,
        "A restic backup to Backblaze B2, and the quarterly restore that tests it.",
        "restic, Backblaze B2",
    ),
)
# doc_id, title, environment, the projects it is about, and how many days ago
# it was first written and last changed.
RUNBOOKS = (
    (
        "rb-restore-backup",
        "Restore a volume from the offsite backup",
        "homelab",
        ("offsite-backups", "photo-library"),
        125,
        20,
    ),
    ("rb-rotate-tailnet-keys", "Rotate the tailnet lock signing keys", "tailscale", ("tailnet-hardening",), 140, 45),
    ("rb-public-site", "Publish the public site and reply to contact messages", "homelab", (), 380, 200),
    (
        "rb-upgrade-containers",
        "Upgrade a container to a new release",
        "homelab",
        ("media-server", "self-hosted-git", "hq"),
        290,
        24,
    ),
)


def projects():
    for name, slug, repository, url, about in PROJECTS:
        Project.objects.create(
            name=name,
            slug=slug,
            category="homelab",
            status="active",
            public_url=url,
            description=about,
            technologies_used=STACKS.get(slug, ""),
            repository_url=f"https://github.com/example/{repository}",
            dependency_updates=repository in OPTED_IN,
        )
    _runbooks()
    _writeups()


def _runbooks():
    today = timezone.localdate()
    for doc_id, title, environment, about, written, changed in RUNBOOKS:
        record = _about(
            DocumentationRecord,
            about,
            doc_id=doc_id,
            title=title,
            doc_type="runbook",
            environment=environment,
            status="active",
            sensitivity="internal",
            last_reviewed=today - timedelta(days=written),
        )
        # Changed since, and mirrored again.
        record.last_reviewed = today - timedelta(days=changed)
        record.save()


def _writeups():
    today = timezone.localdate()
    for slug, title, project, days, topic, tags in WRITEUPS:
        item = _about(
            ContentItem,
            (project,),
            title=title,
            slug=slug,
            content_type="lab_writeup",
            status="published",
            published_url=f"https://example.com/writeups/{slug}/",
            published_at=today - timedelta(days=days),
            topic=topic,
            tags=tags,
        )
        # Each writeup cites the runbooks of the project it is about.
        item.related_documentation.set(DocumentationRecord.objects.filter(related_projects__slug=project))


def _about(model, projects: tuple[str, ...], **fields):
    """A record of ``model``, written about the projects named by slug."""

    record = model.objects.create(**fields)
    record.related_projects.set(Project.objects.filter(slug__in=projects))
    return record


def calendar():
    today = timezone.localdate()
    Entry.objects.create(
        title="Test a restore from the offsite backup",
        starts_on=today + timedelta(days=2),
        starts_at=time(19),
        repeat="monthly",
        interval=3,
    )
    Entry.objects.create(
        title="Patch the host", starts_on=today - timedelta(weeks=26), repeat="weekly", weekdays="5", starts_at=time(9)
    )
    Entry.objects.create(title="Renew example.com", starts_on=today + RENEWS_IN, repeat="yearly")
    _subscribed(today)


# Two subscribed calendars, a school's and a team's, both feeds read.
SCHOOL_FEED = "feed-example-school"
TEAM_FEED = "feed-example-team"


def _subscribed(today):
    """The calendars the operator subscribes to, as the controller's last read
    of their feeds left them: stored through the path a sweep takes."""

    for key, name in ((SCHOOL_FEED, "School"), (TEAM_FEED, "Rec league")):
        ManagedResource.objects.create(key=key, kind=SUBSCRIPTION_KIND, spec={"name": name})

    def day(offset: int) -> str:
        return (today + timedelta(days=offset)).isoformat()

    events = [
        {
            "uid": "assignment-1@example.com",
            "starts": day(3),
            "title": "Problem set due [EX-101]",
            "url": "https://lms.example.com/courses/101/assignments/1",
        },
        {
            "uid": "quiz-2@example.com",
            "starts": f"{day(6)}T15:00:00Z",
            "ends": f"{day(6)}T17:00:00Z",
            "title": "Quiz [EX-101]",
            "location": "Room 4",
        },
        {
            "uid": "section-3@example.com",
            "occurrence": f"{day(1)}T14:00:00Z",
            "starts": f"{day(1)}T14:00:00Z",
            "ends": f"{day(1)}T15:00:00Z",
            "title": "Weekly section [EX-204]",
        },
        {
            "uid": "section-3@example.com",
            "occurrence": f"{day(8)}T14:00:00Z",
            "starts": f"{day(8)}T14:00:00Z",
            "ends": f"{day(8)}T15:00:00Z",
            "title": "Weekly section [EX-204]",
        },
        {"uid": "break-4@example.com", "starts": day(12), "ends": day(17), "title": "Reading week"},
    ]
    team = [
        {
            "uid": "match-5@example.com",
            "starts": f"{day(4)}T23:00:00Z",
            "ends": f"{day(5)}T01:00:00Z",
            "title": "League match",
            "location": "Field 2",
        },
    ]
    report = {
        "ok": True,
        "records": [
            *({"subscription": SCHOOL_FEED, **event} for event in events),
            *({"subscription": TEAM_FEED, **event} for event in team),
        ],
    }
    record_inventory({FEED_KIND: report}, controller_id="example-controller")
    store_events()


# The server, bought refurbished just before it was declared in HQ
# (``history.MACHINE_DAYS``): how long ago, from whom, what, its expense
# category, cost, and how much of its use is the business's.
# The server as an asset, by its slug.
SERVER_ASSET = "sff-server"
SERVER = (430, "eBay", "Small form factor server", "hardware", "389.00", 80)
# How many monthly storage bills were paid since the backups started, the last two days ago.
STORAGE_BILLS = 5
# What running the host has cost, each filed with its receipt: an expense's
# fields, whether it bought the server, and the project it went to by slug.
# The offsite storage is beside it (``_storage``).
SPENDING = (
    (*SERVER, True, None),
    (120, "Newegg", "2 TB backup drive", "hardware", "79.99", 50, False, "offsite-backups"),
    # Renewed a year before the registration next runs out.
    (365 - RENEWS_IN.days, "Cloudflare", "example.com renewal", "domains", "10.46", 100, False, None),
    (3, "APC", "Replacement UPS battery", "hardware", "54.99", 80, False, None),
    # A refund is a negative cost.
    (100, "Newegg", "2 TB backup drive return", "hardware", "-79.99", 50, False, "offsite-backups"),
)
# A switch handed down by a friend: it cost nothing, with no expense, nothing
# written about it and no record beside it, so its page is its facts alone.
SWITCH_ASSET = "hallway-switch"
SWITCH = (300, "8-port gigabit switch", "networking")


def _storage(today):
    """The storage bills, on one day of each month, a day every month has; the
    backups hold family photos as well as the lab's volumes."""

    last = today - timedelta(days=2)
    months = last.year * 12 + last.month - 1
    for month in range(months, months - STORAGE_BILLS, -1):
        paid = last.replace(year=month // 12, month=month % 12 + 1, day=min(last.day, 28))
        yield (
            (today - paid).days,
            "Backblaze",
            "Offsite backup storage",
            "hosting",
            "6.95",
            50,
            False,
            "offsite-backups",
        )


def money():
    """The host as an asset, and what running it has cost, every expense with
    its receipt, and a switch nothing else is about."""

    machine = Kind.MACHINE.of(MACHINE)
    today = timezone.localdate()
    asset = Asset.objects.create(
        item_name=SERVER[2],
        slug=SERVER_ASSET,
        vendor=SERVER[1],
        category="server_hardware",
        purchase_date=today - timedelta(days=SERVER[0]),
        total_cost=Decimal(SERVER[4]),
        business_use_percentage=SERVER[5],
        payment_method="credit",
        infrastructure=machine,
        infrastructure_name=MACHINE,
    )
    asset.related_projects.set(Project.objects.exclude(slug__in=("offsite-backups", ARCHIVED)))
    for *fields, bought, project in (*SPENDING, *_storage(today)):
        spent = expense(*fields, project=project, asset=asset if bought else None)
        receipt(spent, related_expense=spent)
    days, name, category = SWITCH
    Asset.objects.create(
        item_name=name,
        slug=SWITCH_ASSET,
        category=category,
        purchase_date=today - timedelta(days=days),
        total_cost=Decimal(0),
    )


def expense(days, vendor, item, category, cost, business_use, *, project=None, asset=None):
    machine = Kind.MACHINE.of(MACHINE)
    return Expense.objects.create(
        date=timezone.localdate() - timedelta(days=days),
        vendor=vendor,
        item=item,
        category=category,
        total_cost=Decimal(cost),
        business_use_percentage=business_use,
        payment_method="credit",
        related_asset=asset,
        related_project=Project.objects.get(slug=project) if project else None,
        about=machine if asset else "",
        about_name=MACHINE if asset else "",
    )


def receipt(spent, content=_RECEIPT, extension="pdf", kind="application/pdf", **filed):
    """``spent``'s receipt, a file of ``kind`` holding ``content``."""

    return Receipt.objects.create(
        file=ContentFile(content, name=f"receipt-{spent.vendor.lower()}-{spent.date.isoformat()}.{extension}"),
        original_filename=f"{spent.vendor} receipt.{extension}",
        content_type=kind,
        size_bytes=len(content),
        vendor=spent.vendor,
        date=spent.date,
        amount=spent.total_cost,
        **filed,
    )
