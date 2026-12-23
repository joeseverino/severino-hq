"""The search index: what it holds of each record, how it ranks, and who it answers."""

from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.projects.models import Project
from hq.platform.application.search import apply_search, global_search
from hq.platform.application.security import MCP_INTERFACE, AuthorizationError, agent_principal, cli_principal
from hq.platform.core import revisions
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import declare

from ..backends import search_backend
from ..models import SearchDocument
from ..registry import by_scope
from ..services import reproject

OPERATOR = cli_principal()
# An agent granted only the baseline read.
READER = agent_principal("example-agent", MCP_INTERFACE, frozenset({"read"}))


def searched(scope: str, query: str):
    """The list of a scope's records searched for ``query``, best first."""

    records = by_scope()[scope].model.objects.all()
    return apply_search(records, scope=scope, query=query, principal=OPERATOR).order_by("_search_rank")


def hits(scope: str, query: str) -> list[str]:
    """The identifiers a list searched for ``query`` holds, best first."""

    found = searched(scope, query).values_list(by_scope()[scope].identifier_field, flat=True)
    return [str(each) for each in found]


def group(query: str, scope: str) -> dict:
    """What a search of everything answers for one scope."""

    (found,) = [each for each in global_search(query, principal=OPERATOR)["groups"] if each["scope"] == scope]
    return found


def body(scope: str, object_id: str) -> str:
    return SearchDocument.objects.get(scope=scope, object_id=object_id).body


class IndexTests(TestCase):
    def test_prefix_search_follows_a_record_and_a_save_that_changes_no_word_writes_nothing(self):
        project = Project.objects.create(name="Operations console", technologies_used="Django SQLite")
        self.assertEqual(hits("projects", "oper djan"), [project.slug])

        table = SearchDocument._meta.db_table
        before = revisions.read().counts[table]
        project.save()
        self.assertEqual(revisions.read().counts[table], before)

        project.name, project.technologies_used = "Command center", "Python"
        project.save()
        self.assertEqual((hits("projects", "djan"), hits("projects", "comm pyth")), ([], [project.slug]))

        project.delete()
        self.assertEqual(hits("projects", "comm"), [])
        # The full-text table stands for exactly the documents beside it.
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO search_index_fts(search_index_fts) VALUES ('integrity-check')")

    def test_reprojection_redraws_each_row_from_its_record_and_drops_the_rest(self):
        missing = Project.objects.create(name="Recovery target")
        stale = Project.objects.create(name="Lighthouse")
        SearchDocument.objects.filter(scope="projects", object_id=missing.slug).delete()
        SearchDocument.objects.filter(scope="projects", object_id=stale.slug).update(body="harbor")
        SearchDocument.objects.create(scope="projects", object_id="example-gone", body="orphan")
        SearchDocument.objects.create(scope="example.retired", object_id="1", body="orphan")

        counts = reproject()

        self.assertEqual((counts["created"], counts["updated"], counts["deleted"]), (1, 1, 2))
        self.assertEqual(hits("projects", "recovery"), [missing.slug])
        self.assertEqual(hits("projects", "lighthouse"), [stale.slug])
        self.assertEqual((hits("projects", "harbor"), hits("projects", "orphan")), ([], []))
        self.assertFalse(SearchDocument.objects.filter(scope="example.retired").exists())
        # Every row already stands as drawn, so a second pass writes nothing.
        self.assertEqual((reproject()["created"], reproject()["updated"]), (0, 0))

    def test_no_word_a_change_takes_out_lingers_in_the_index(self):
        # A row's own delete scrubs its words, and a redraw's are scrubbed at its end.
        first, second = (
            SearchDocument.objects.create(scope="projects", object_id=each, title=f"Quartermaster {each}")
            for each in ("one", "two")
        )
        first.delete()
        with search_backend.scrubbed_after():
            second.delete()
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM search_index_fts_data WHERE instr(block, CAST('uartermast' AS BLOB))")
            self.assertEqual(cursor.fetchone(), (0,))

    def test_a_structured_field_is_indexed_as_words_on_one_line_each(self):
        """The snippet under a result is cut out of the body, a fixed number of
        characters around the match: Python's punctuation or a value's own line
        breaks there would be shown in place of its context."""

        policy = '{\r\n  "grants": [\r\n    {"dst": ["*"]}\r\n  ]\r\n}'
        declare(
            "example-node",
            "example.device",
            {"hostname": "alpha", "key_expiry_disabled": False, "tags": []},
            conditions=[{"type": "Ready", "status": "True"}],
        )
        declare("example-policy", "example.policy", {"document": policy})

        node = body("infrastructure", "example-node")

        for said in ("Hostname: alpha", "Key expiry disabled: no", "Type: Ready"):
            self.assertIn(said, node)
        for python in ("{", "}", "[", "]", "'", "False"):
            self.assertNotIn(python, node)
        (document,) = [
            line for line in body("infrastructure", "example-policy").split("\n") if line.startswith("Document:")
        ]
        self.assertIn('"grants"', document)
        self.assertNotRegex(document, r"\r|  ")

    def test_a_record_says_each_field_once_and_names_its_connection_only_to_be_found(self):
        spec = {"zone": "example.com"}
        status = {**spec, "connection_ref": "example-dns", "zone_id": "example-id"}
        declare("example-zone", "cloudflare.zone", spec, status=status)

        lines = body("infrastructure", "example-zone").splitlines()

        self.assertEqual(lines.count("Domain: example.com"), 1)
        self.assertIn("Zone ID: example-id", lines)
        self.assertNotIn("example-dns", " ".join(lines))
        self.assertEqual(hits("infrastructure", "example-dns"), ["example-zone"])


class RankTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Bodies that differ only in one token, created out of id order, then a better and a worse match.
        cls.tied = sorted(Project.objects.create(name=f"Tied ledger {letter}").slug for letter in "cadb")
        cls.best = Project.objects.create(name="Zebra ledger ledger ledger").slug
        cls.least = Project.objects.create(name="Aardvark", notes="ledger " + "filler " * 40).slug
        cls.logs = [
            AuditLog.objects.create(action="login", object_type="user", message="tied entry") for _ in range(11)
        ]

    def test_a_better_match_leads_and_a_tie_is_broken_by_the_id_as_text(self):
        """Object ids are text in the index, so 10 sorts before 9: the rule is
        one comparison for every scope, not one per identifier type."""

        ranked = [self.best, *self.tied, self.least]
        self.assertEqual(hits("projects", "ledger"), ranked)
        self.assertEqual(hits("audit", "tied entry"), sorted(str(log.pk) for log in self.logs))
        # A search of everything answers the same order, cut to each scope's own few.
        for limit in (1, 3, 8):
            with self.subTest(limit=limit):
                found = search_backend.search_scopes(scopes=["projects", "audit"], query="ledger", limit=limit)
                self.assertEqual([identifier for identifier, _snippet in found["projects"]], ranked[:limit])

    def test_a_searched_list_is_one_statement_that_filters_orders_counts_and_caps_as_any_other(self):
        # The first search in a process also asks whether the index exists.
        listed = searched("projects", "ledger")
        list(listed)
        with self.assertNumQueries(1):
            self.assertEqual([project._search_rank for project in listed.all()], list(range(1, 7)))
        with self.assertNumQueries(1):
            self.assertEqual(listed.all().count(), 6)
        # However many match, the statement is the same one.
        self.assertEqual(listed.query.sql_with_params()[0], searched("projects", "zebra").query.sql_with_params()[0])
        tied = listed.filter(name__startswith="Tied").order_by("-name")
        self.assertEqual([project.slug for project in tied], self.tied[::-1])
        self.assertEqual(Project.objects.filter(pk__in=listed.values("pk")).count(), 6)
        with self.assertNumQueries(0):
            self.assertEqual(list(searched("projects", "  ")), [])
        with mock.patch("hq.platform.application.search.MAX_SEARCH_RESULTS", 2):
            self.assertEqual(hits("projects", "ledger"), [self.best, self.tied[0]])

    def test_a_search_of_everything_reads_the_index_once_and_only_the_scopes_it_hits(self):
        global_search("tied", principal=OPERATOR)
        for query, hit in (("tied", {"audit", "projects"}), ("zzzznomatchhere", set())):
            with self.subTest(query=query), CaptureQueriesContext(connection) as queries:
                outcome = global_search(query, principal=OPERATOR)

            self.assertEqual({each["scope"] for each in outcome["groups"] if each["count"]}, hit)
            self.assertEqual(len(queries), 1 + len(hit))

    def test_a_scope_the_principal_lacks_is_neither_read_nor_told(self):
        with CaptureQueriesContext(connection) as queries:
            outcome = global_search("tied", principal=READER)

        scopes = {each["scope"] for each in outcome["groups"]}
        self.assertIn("projects", scopes)
        self.assertNotIn("audit", scopes)
        self.assertFalse([query["sql"] for query in queries if "audit" in query["sql"]])
        with self.assertRaises(AuthorizationError):
            apply_search(AuditLog.objects.all(), scope="audit", query="tied", principal=READER)


class ResultTests(TestCase):
    def test_a_result_is_named_and_linked_as_its_record_and_shows_the_words_that_matched(self):
        node = declare("example-tailnet-node", "tailscale.device", {"node_id": "nNODE", "name": "Example node"})
        doc = DocumentationRecord.objects.create(
            doc_id="rb-example-lighthouse",
            title="Example lighthouse",
            doc_type="runbook",
            obsidian_path="Runbooks/example-lighthouse.md",
            notes="Renew its certificate each month.",
        )

        # Titled by the name it stands for, and still found by its key and its kind.
        self.assertEqual(hits("infrastructure", node.key), [node.key])
        (item,) = group("tailscale", "infrastructure")["items"]
        self.assertEqual(
            (item["title"], item["badge"], item["url"]), ("Example node", node.kind_label, node.get_absolute_url())
        )
        # A snippet is cut from the record's words, never its title or identifiers.
        for query, matched in (("lighthouse", ""), ("renew", "Renew")):
            with self.subTest(query=query):
                (item,) = group(query, "documentation")["items"]
                self.assertEqual((item["title"], item["badge"]), (doc.title, doc.doc_id))
                self.assertEqual("".join(text for text, _hit in item["snippet"]), doc.notes)
                self.assertEqual("".join(text for text, hit in item["snippet"] if hit), matched)

    def test_hits_that_read_alike_are_one_result_counted_and_dated_by_the_latest(self):
        stamps = [timezone.now() - timedelta(days=days) for days in (3, 1, 2)]
        for stamp in stamps:
            AuditLog.objects.create(action="login", object_type="user", message="repeated example", created_at=stamp)
        AuditLog.objects.create(action="login", object_type="user", message="repeated example once more")

        found = group("repeated", "audit")

        self.assertEqual((len(found["items"]), found["count"]), (2, len(stamps) + 1))
        (alike,) = [item for item in found["items"] if item["times"] == len(stamps)]
        self.assertEqual(alike["timestamp"], max(stamps))
        self.assertIn(str(len(stamps)), alike["repeated"])
