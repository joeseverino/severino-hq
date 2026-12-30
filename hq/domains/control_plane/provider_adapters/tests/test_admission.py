"""Adding a provider is writing its modules and admitting it once.

Everything else HQ knows about a provider is gathered from what the admitted
module declares, so these tests hold the gathering rather than a list.
"""

from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase

from hq.domains.control_plane import provider_adapters as admission, providers
from hq.domains.control_plane.connection_shapes import API_TOKEN, LOGIN
from hq.domains.control_plane.inbound_spec import InboundSpec
from hq.domains.control_plane.observations import admitted
from hq.domains.control_plane.provider_adapters import (
    ADMITTED,
    CONNECTIONS,
    OBSERVATIONS,
    undeclared_connections,
)
from hq.domains.control_plane.provider_spec import ConnectionKind
from hq.domains.control_plane.providers import PROVIDERS

EXAMPLE = ConnectionKind("Example", "scoped", API_TOKEN)


def events(name: str = "example.changed"):
    """A synthetic provider's events, each making an example reading due."""

    return InboundSpec({name: ("example.thing",)}, named={name: "Example changed"})


class ConnectionAdmissionTests(SimpleTestCase):
    def test_an_admitted_module_brings_its_connection(self):
        module = SimpleNamespace(CONNECTIONS={"example_api": EXAMPLE})

        found = admission.admitted((*ADMITTED, module), "CONNECTIONS")

        self.assertIs(found["example_api"], EXAMPLE)
        self.assertEqual(list(found)[: len(CONNECTIONS)], list(CONNECTIONS))

    def test_one_provider_is_declared_once(self):
        first = SimpleNamespace(CONNECTIONS={"example_api": EXAMPLE})
        second = SimpleNamespace(CONNECTIONS={"example_api": ConnectionKind("Other", "coarse", LOGIN)})

        with self.assertRaisesRegex(ValueError, "example_api"):
            admission.admitted((first, second), "CONNECTIONS")

    def test_a_kind_naming_an_undeclared_connection_is_found(self):
        acting = SimpleNamespace(connection_providers=("example_api",), issued_by="")
        issued = SimpleNamespace(connection_providers=(), issued_by="example_ca")

        self.assertEqual(undeclared_connections((acting, issued), CONNECTIONS), ["example_api", "example_ca"])

    def test_a_connection_is_used_by_what_hq_does_through_it(self):
        issued = SimpleNamespace(kind="example.certificate", connection_providers=(), issued_by="example_ca")
        connections = {"example_ca": EXAMPLE, "example_api": EXAMPLE}

        uses = admission.connection_uses((issued,), connections, {})

        self.assertEqual(uses["example_ca"], ("example.certificate",))
        self.assertEqual(uses["example_api"], ())


class RecordAdmissionTests(SimpleTestCase):
    def test_a_kind_names_a_record_exactly_when_a_sweep_reads_it(self):
        swept = next(spec for spec in PROVIDERS.values() if spec.record is not None)
        unswept = next(spec for spec in PROVIDERS.values() if not spec.sweeps)

        for spec in (replace(swept, record=None), replace(unswept, record=swept.record)):
            with (
                self.subTest(kind=spec.kind),
                mock.patch.object(providers, "DECLARATIONS", (spec,)),
                self.assertRaisesRegex(ValueError, spec.kind),
            ):
                providers._registry()


class InboundAdmissionTests(SimpleTestCase):
    def test_every_event_makes_due_a_reading_hq_names_and_stores_or_reads_itself(self):
        from hq.platform.application.entity_links import kind_label
        from hq.platform.application.outbound_work import reader_of

        unnamed = kind_label("example.undeclared")
        for provider, spec in admission.INBOUND.items():
            for event, kinds in spec.events.items():
                with self.subTest(provider=provider, event=event):
                    self.assertTrue(
                        all(kind in OBSERVATIONS or kind in PROVIDERS or reader_of(kind) for kind in kinds), kinds
                    )
                    self.assertNotIn(unnamed, [kind_label(kind) for kind in kinds])


class ObservedTests(SimpleTestCase):
    def test_a_kind_hq_acts_on_says_what_it_acts_through_and_never_both(self):
        from dataclasses import replace

        for kind, change in (
            ("adguard.rewrite", {"connection_providers": ()}),
            ("host.unit", {"connection_providers": ("ssh",)}),
        ):
            with self.subTest(kind), self.assertRaisesRegex(ValueError, "exactly one"):
                replace(PROVIDERS[kind], **change)


class ProviderReadsTests(SimpleTestCase):
    def test_every_kind_hq_keeps_is_read_by_a_provider_and_each_part_with_what_it_needs(self):
        from hq.domains.control_plane.providers import provider_reads

        every = [(provider, read) for provider, reads in provider_reads().items() for read in reads]
        listed = {(provider, read.kind, read.source, read.part): read for provider, read in every}
        # Nothing a provider reads is listed twice.
        self.assertEqual(len(listed), len(every))
        named = {read.kind for read in listed.values()}
        provided = {kind for kind, spec in OBSERVATIONS.items() if spec.provider is not None}
        self.assertLessEqual({*provided, *(kind for kind, spec in PROVIDERS.items() if spec.sweeps)}, named)
        self.assertFalse({kind for kind, spec in PROVIDERS.items() if not spec.sweeps} & named)
        for kind, spec in PROVIDERS.items():
            for part in spec.parts:
                if part.provider and part.provider not in spec.connection_providers:
                    with self.subTest(kind=kind, part=part.name):
                        self.assertLessEqual(
                            set(part.requires), set(listed[(part.provider, kind, "part", part.name)].permissions)
                        )


def _sample(*, minute=0, cpu=0, started="2026-10-31T11:00:00+00:00", **fields):
    """One runtime sample of a container, ``minute`` minutes into its sweeps."""

    return {
        "host": "example-box",
        "container": "web",
        "started_at": started,
        "cpu_time": cpu,
        "usage_read_at": f"2026-10-31T12:{minute:02}:00+00:00",
        **fields,
    }


def _hour(*, minute=0, used, spent=40, resets="2030-01-02T17:50:00+00:00", **fields):
    """One sweep's record of the GitHub App's hourly allowance."""

    return {
        "connection_ref": "example-app",
        "installation": 7,
        "limit": 5000,
        "used": used,
        "remaining": 5000 - used,
        "resets_at": resets,
        "started_at": f"2030-01-02T17:{minute:02}:00+00:00",
        "spent": spent,
        **fields,
    }


def _route(unread):
    return {"connection_ref": "edge-1", "domain": "app.example.com", "certificate_unread": unread}


def _unit(condition, condition_at):
    return {"unit": "example-backup.service", "condition": condition, "condition_at": condition_at}


def _health(upgrades: int, since: str | None) -> dict:
    """A host health record of example-host stating ``upgrades``, read at ``since`` and dated from it."""

    return {"machine": "example-host", "security_upgrades": upgrades, "read_at": since, "security_since": since}


def _ran(day: int, outcome: str) -> dict:
    """An update run of example/app started on ``day`` that ended as ``outcome``."""

    return {"repositories": ["example/app"], "outcome": outcome, "started_at": f"2026-10-0{day}T12:00:00+00:00"}


class FromLastTests(SimpleTestCase):
    """A reading HQ derives from the one it last stored, never from what a controller sends."""

    def test_every_reading_derived_from_the_last_is_shown_at_work(self):
        from hq.domains.control_plane.observations.caddy import unread_again
        from hq.domains.control_plane.observations.github import carry_held, with_others_spent, with_standing_runs
        from hq.domains.control_plane.observations.host import security_waiting_since, skipped_before_boot
        from hq.domains.control_plane.observations.portainer import with_cpu_share

        held = {"repository": "example/app", "number": 1}
        # Each derivation: the records last stored, the one sent now, and what HQ keeps of it.
        examples = {
            with_cpu_share: (
                # Half a core across a minute of one run.
                ([_sample(cpu=900_000_000_000)], _sample(minute=1, cpu=930_000_000_000), {"cpu_percent": 50.0}),
                # One sample is everything since the start, never current use.
                ([], _sample(cpu=86_400_000_000_000), {"cpu_percent": None}),
                (
                    [_sample(cpu=900)],
                    _sample(minute=1, cpu=1, started="2026-10-31T12:00:30+00:00"),
                    {"cpu_percent": None},
                ),
                ([], _sample(cpu_percent=99.0), {"cpu_percent": None}),
            ),
            with_others_spent: (
                # What GitHub counted beyond the last sweep's own spend.
                ([_hour(used=100)], _hour(minute=5, used=165), {"others_spent": 25}),
                ([], _hour(used=3000), {"others_spent": None}),
                # A sweep that reports twice, what was asked for and the rest, keeps what it said first.
                ([_hour(used=165, others_spent=25)], _hour(used=165), {"others_spent": 25}),
                (
                    [_hour(used=100)],
                    _hour(minute=5, used=4000, resets="2030-01-02T18:50:00+00:00"),
                    {"others_spent": None},
                ),
                ([_hour(used=500)], _hour(minute=5, used=300), {"others_spent": 0}),
                ([], _hour(used=100, others_spent=5000), {"others_spent": None}),
            ),
            carry_held: (
                ([held], {"repository": "example/app", "carried": True}, held),
                ([held], {"repository": "example/other", "carried": True}, None),
                ([held], {"repository": "example/app", "number": 2}, {"number": 2}),
            ),
            with_standing_runs: (
                ([_ran(1, "ok")], _ran(2, "ok"), {"started_at": _ran(2, "ok")["started_at"]}),
                ([_ran(1, "handed_off")], _ran(1, "failed"), {"outcome": "failed"}),
            ),
            security_waiting_since: (
                # Dated from the first reading of a run that each stated some, and undated once none wait.
                ([_health(1, "a")], _health(2, "b"), {"security_since": "a"}),
                ([_health(0, None)], _health(2, "b"), {"security_since": "b"}),
                ([_health(1, "a")], _health(0, "b"), {"security_since": None}),
            ),
            skipped_before_boot: (
                # A restart leaves a unit's condition unchecked, not met.
                ([_unit("no", "a")], _unit("no", ""), {"condition": "no", "condition_at": "a"}),
                ([_unit("no", "a")], _unit("yes", "b"), {"condition": "yes", "condition_at": "b"}),
                ([_unit("yes", "a")], _unit("no", ""), {"condition_at": ""}),
            ),
            unread_again: (
                # Said twice in a row, and never carried past a read that says otherwise.
                ([_route("a")], _route("a"), {"unread_again": True}),
                ([_route("a")], _route("b"), {"unread_again": False}),
                ([_route("")], _route(""), {"unread_again": False}),
                ([], _route("a"), {"unread_again": False}),
            ),
        }

        specs = (*OBSERVATIONS.values(), *PROVIDERS.values())
        self.assertEqual(set(examples), {spec.from_last for spec in specs if spec.from_last})
        for derive, cases in examples.items():
            for last, sent, kept in cases:
                with self.subTest(derive=derive.__name__, sent=sent):
                    derived = derive(last, [dict(sent)])
                    self.assertEqual(
                        [{key: record.get(key) for key in kept} for record in derived], [kept] if kept else []
                    )
        derived = with_others_spent([_hour(used=100)], [_hour(minute=5, used=165, spent=12)])
        (counted,) = admitted("github.allowance", derived)[0]
        self.assertIn("others 25", OBSERVATIONS["github.allowance"].describe(counted))
