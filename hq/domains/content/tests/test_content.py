"""The content index's sync, and what a writeup's or page's own page says of it."""

import datetime

from django.test import TestCase, override_settings
from django.urls import reverse

from hq.domains.content.content_sync import (
    ContentSyncError,
    fetch_content_index,
    sync_content_index,
)
from hq.domains.content.models import ContentItem
from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.projects.models import Project
from hq.platform.application.host_work import NO_CONTENT_INDEX
from hq.platform.application.markup_testing import elements, links, select, text
from hq.platform.application.outbound_work import run_now
from hq.platform.application.security import cli_principal
from hq.platform.application.tests import network
from hq.platform.core.testing import SignedInTestCase

INDEX = "https://example.test/content-index.json"


@override_settings(
    CONTENT_INDEX_URL="https://example.com/content-index.json",
    CONTENT_INDEX_PROJECT_SLUG="example-site",
    CF_ACCESS_CLIENT_ID="client-id",
    CF_ACCESS_CLIENT_SECRET="client-secret",
)
class ContentSyncTests(TestCase):
    def test_what_the_site_says_is_reflected_by_slug_and_a_persons_classification_is_kept(self):
        project = Project.objects.create(name="Example Site", slug="example-site")
        entry = {
            "slug": "example-writeup",
            "title": "Example writeup",
            "published_at": "2026-05-10T00:00:00.000Z",
            "technologies": ["tailscale", "", None, "caddy"],
            "url": "https://example.com/portfolio/example-writeup/",
        }
        bare = {"slug": " bare ", "description": "  " + "d" * 200, "published_at": "not a date"}
        index = {"items": [entry, bare, "not an entry", {"slug": "  ", "title": "No slug"}]}

        stats = sync_content_index(payload=index)

        self.assertEqual(stats, {"created": 2, "updated": 0, "total": 2, "project": "example-site"})
        item = ContentItem.objects.get(slug="example-writeup")
        self.assertEqual((item.status, item.tags), (ContentItem.Status.PUBLISHED, "tailscale, caddy"))
        self.assertEqual(item.published_at, datetime.date(2026, 5, 10))
        self.assertEqual(list(item.related_projects.all()), [project])
        derived = ContentItem.objects.get(slug="bare")
        self.assertEqual((derived.title, derived.topic, derived.published_at), ("bare", "d" * 200, None))

        ContentItem.objects.filter(pk=item.pk).update(content_type=ContentItem.Type.CASE_STUDY)
        entry["title"] = "Example writeup, updated"
        for updated in (1, 0):
            stats = sync_content_index(payload=index)
            self.assertEqual((stats["created"], stats["updated"]), (0, updated))
        item.refresh_from_db()
        self.assertEqual((item.title, item.content_type), (entry["title"], ContentItem.Type.CASE_STUDY))

    def moved_to(self, location):
        """Each request a fetch makes when the index moves to ``location``,
        with the Access token it carried, and whether the fetch read the index."""

        asked = []

        def site(request):
            token = [request.headers.get(f"CF-Access-Client-{part}") for part in ("Id", "Secret")]
            asked.append((str(request.url), *token))
            return network.moved(location) if len(asked) == 1 else network.Response({"items": []})

        with network.answering(site):
            try:
                fetch_content_index(INDEX)
            except ContentSyncError:
                return asked, False
        return asked, True

    def test_the_access_token_goes_only_to_the_origin_asked(self):
        token = ("client-id", "client-secret")
        same = "https://example.test/v2/content-index.json"
        self.assertEqual(self.moved_to(same), ([(INDEX, *token), (same, *token)], True))
        for location in ("http://example.test/v2/content-index.json", "https://elsewhere.example/content-index.json"):
            with self.subTest(location=location):
                self.assertEqual(self.moved_to(location), ([(INDEX, *token)], False))

    def test_what_is_no_index_is_refused_and_one_too_large_is_not_read_through(self):
        sent = []

        def endless():
            while True:
                sent.append(1)
                yield b" " * 65536

        with (
            network.answering(lambda _request: network.Response(content=endless())),
            self.assertRaisesMessage(ContentSyncError, "larger than an index"),
        ):
            fetch_content_index(INDEX)
        self.assertLess(len(sent), 1000)

        with self.assertRaises(ContentSyncError):
            sync_content_index(payload={"nope": True})

    @override_settings(CONTENT_INDEX_URL="")
    def test_a_host_with_no_content_index_syncs_nothing_and_succeeds(self):
        with network.answering(lambda request: self.fail(f"fetched {request.url}")):
            job = run_now("content.sync", principal=cli_principal())

        self.assertEqual((job.state, job.note), (job.State.SUCCEEDED, NO_CONTENT_INDEX))
        self.assertFalse(ContentItem.objects.exists())


class ContentPageTests(SignedInTestCase):
    def test_a_drafts_date_is_planned_and_its_own_vault_note_is_its_source(self):
        draft = ContentItem.objects.create(
            title="Example draft", slug="example-draft", published_at=datetime.date(2030, 1, 2)
        )
        note = DocumentationRecord.objects.create(
            doc_id="writeup-example",
            title="Example draft",
            doc_type=DocumentationRecord.DocType.PUBLIC_ARTICLE_DRAFT,
            obsidian_path="example/example-draft/index.md",
        )
        runbook = DocumentationRecord.objects.create(doc_id="rb-example-publish", title="Publish an example")
        draft.related_documentation.add(note, runbook)

        page = self.client.get(draft.get_absolute_url())

        terms = [term.text for term in elements(page, "dt")]
        self.assertIn("Planned date", terms)
        self.assertNotIn("Published", terms)
        (source,) = select(page, "title", "writeup-example")
        self.assertEqual(source.text.strip(), "example/example-draft/index.md")

    def test_a_list_says_where_it_is_published_only_when_that_is_one_site(self):
        site = Project.objects.create(name="Example Site", slug="example-site", public_url="https://example.com/")
        for slug, url, said in (
            ("draft", "", 0),
            ("first", "https://example.com/portfolio/first/", 1),
            ("second", "https://example.com/portfolio/second/", 1),
            ("elsewhere", "https://example.org/elsewhere/", 0),
        ):
            status = ContentItem.Status.PUBLISHED if url else ContentItem.Status.DRAFT
            ContentItem.objects.create(title=slug, slug=slug, status=status, published_url=url)
            with self.subTest(after=slug):
                page = self.client.get(reverse("content:writeups"))

                self.assertEqual(text(page).count("Published on"), said)
                self.assertEqual(("example.com", site.get_absolute_url()) in links(page), bool(said))

    def test_each_half_of_the_content_lists_its_own_kind_and_adds_one_of_it(self):
        page = ContentItem.objects.create(title="Contact", slug="contact", content_type=ContentItem.Type.PAGE)
        writeup = ContentItem.objects.create(title="Writeup", slug="writeup")

        for route, held in (("writeups", writeup), ("pages", page)):
            with self.subTest(route=route):
                listed = self.client.get(reverse(f"content:{route}")).context["object_list"]
                self.assertEqual([row["slug"] for row in listed], [held.slug])
        form = self.client.get(reverse("content:create"), {"content_type": "page"}).context["form"]
        self.assertEqual(form.initial["content_type"], "page")
