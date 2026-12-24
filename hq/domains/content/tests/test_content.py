"""What a writeup's or page's own page says of it."""

import datetime

from django.urls import reverse

from hq.domains.content.models import ContentItem
from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.projects.models import Project
from hq.platform.application.markup_testing import elements, links, select, text
from hq.platform.core.testing import SignedInTestCase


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
