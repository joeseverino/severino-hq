"""The search index: what it holds of each record, how it ranks, and who it answers."""

from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.db import DEFAULT_DB_ALIAS, connection
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.projects.models import Project
from hq.platform.application.inbound import apply_events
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
        missing, stale = (declare(key, "example.device", {"hostname": key}) for key in ("recovery", "lighthouse"))
        drawn = SearchDocument.objects.filter(scope="infrastructure")
        drawn.filter(object_id=missing.key).delete()
        drawn.filter(object_id=stale.key).update(title="", identifiers="", body="harbor")
        SearchDocument.objects.create(scope="infrastructure", object_id="example-gone", body="orphan")
        # A record now searched where it lies keeps no drawn row.
        SearchDocument.objects.create(scope="projects", object_id="1", body="orphan")

        counts = reproject()

        self.assertEqual((counts["created"], counts["updated"], counts["deleted"]), (1, 1, 2))
        self.assertEqual(hits("infrastructure", "recovery"), [missing.key])
        self.assertEqual(hits("infrastructure", "lighthouse"), [stale.key])
        self.assertEqual((hits("infrastructure", "harbor"), hits("infrastructure", "orphan")), ([], []))
        self.assertFalse(SearchDocument.objects.filter(scope="projects").exists())
        # Every row already stands as drawn, so a second pass writes nothing.
        self.assertEqual((reproject()["created"], reproject()["updated"]), (0, 0))

    def test_no_word_a_change_takes_out_lingers_in_the_index(self):
        from ..in_place import index_of

        # A row's own delete scrubs its words, and a redraw's are scrubbed at its end.
        first, second = (
            SearchDocument.objects.create(scope="infrastructure", object_id=each, title=f"Quartermaster {each}")
            for each in ("one", "two")
        )
        project = Project.objects.create(name="Quartermaster", notes="Quartermaster's")
        first.delete()
        with search_backend.scrubbed_after():
            second.delete()
        project.name, project.slug, project.notes = "Lighthouse", "lighthouse", ""
        project.save()
        for index in ("search_index_fts", index_of(by_scope()["projects"])):
            with self.subTest(index), connection.cursor() as cursor:
                cursor.execute(f"SELECT count(*) FROM {index}_data WHERE instr(block, CAST('uartermast' AS BLOB))")
                self.assertEqual(cursor.fetchone(), (0,))

    def test_an_event_is_found_however_it_was_stored(self):
        arrived = {
            "provider": "host",
            "event": "unit.job.done",
            "subject": "example.service",
            "delivery_id": "example-delivery-1",
            "received_at": timezone.now().isoformat(),
        }
        apply_events({"source": "host", "events": [arrived]}, principal=OPERATOR)

        self.assertEqual(len(hits("inbound_events", "example-delivery-1")), 1)
        self.assertEqual(group("example-delivery-1", "inbound_events")["count"], 1)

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


class RemadeTableTests(TransactionTestCase):
    def test_an_index_not_as_declared_is_built_again_from_its_table(self):
        """What a restored database, an older release's or a migration that made the table anew leaves."""

        from .. import in_place

        kept = Project.objects.create(name="Lighthouse")
        with connection.schema_editor() as editor:
            editor._remake_table(Project)
        late = Project.objects.create(name="Lighthouse annex")

        call_command("migrate", verbosity=0)

        self.assertEqual(set(hits("projects", "lighthouse")), {kept.slug, late.slug})
        self.assertEqual(in_place.install(by_scope().values(), DEFAULT_DB_ALIAS), [])


class RankTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Titles that differ only in one token, newest first, then a better and a worse match.
        cls.tied = [Project.objects.create(name=f"Tied ledger {letter}").slug for letter in "cadb"][::-1]
        cls.best = Project.objects.create(name="Zebra ledger ledger ledger").slug
        cls.least = Project.objects.create(name="Aardvark", notes="ledger " + "filler " * 40).slug
        cls.logs = [
            AuditLog.objects.create(action="login", object_type="user", message="tied entry") for _ in range(11)
        ]

    def test_a_better_match_leads_and_of_equals_the_newest(self):
        ranked = [self.best, *self.tied, self.least]
        self.assertEqual(hits("projects", "ledger"), ranked)
        self.assertEqual(hits("audit", "tied entry"), [str(log.pk) for log in reversed(self.logs)])
        # A search of everything answers the same order, cut to each scope's own few.
        scopes = [by_scope()[scope] for scope in ("projects", "audit")]
        slugs = dict(Project.objects.values_list("pk", "slug"))
        for limit in (1, 3, 8):
            with self.subTest(limit=limit):
                found = search_backend.search_scopes(scopes=scopes, query="ledger", limit=limit)
                self.assertEqual([slugs[key] for key, _snippet in found["projects"]], ranked[:limit])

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
        # SQLite reads a text no further than a null byte.
        self.assertEqual([each.slug for each in searched("projects", "zeb\0ledger")], [self.best])
        tied = listed.filter(name__startswith="Tied").order_by("-name")
        self.assertEqual([project.slug for project in tied], sorted(self.tied, reverse=True))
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

    def test_a_private_field_hq_fills_is_found_by_no_older_message_that_lists_it(self):
        changes = {"about_name": ["Quartermaster", "Lighthouse"], "category": ["Domains", "Harbor"]}
        AuditLog.objects.create(
            action="updated",
            object_type="Expense",
            message="About name: Quartermaster to Lighthouse; Category: Domains to Harbor",
            metadata={"changes": changes},
        )

        self.assertEqual([len(hits("audit", word)) for word in ("quartermaster", "harbor")], [0, 1])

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
