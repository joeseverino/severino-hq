"""Bounded schema generation through Django's real in-process WSGI stack.

Every operation the document declares is generated valid and invalid, called
with the authority it declares, and judged by Schemathesis's own checks: a
valid request is accepted, an invalid one refused with a declared refusal,
and a request without a good token refused. A read of the record the document
gives as its example finds it, and a token without a scope the document lists
is refused that call, told which to ask for.
"""

import re
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from socket import gaierror
from typing import Annotated
from unittest.mock import Mock, patch
from urllib.parse import unquote

import schemathesis
from django.core.wsgi import get_wsgi_application
from django.test import override_settings, tag
from django.urls import reverse
from hypothesis import HealthCheck, settings, strategies as st
from schemathesis.config import SchemathesisConfig
from schemathesis.generation import GenerationMode
from schemathesis.generation.hypothesis.builder import HypothesisTestConfig, HypothesisTestMode, create_test
from schemathesis.generation.hypothesis.examples import generate_one
from schemathesis.generation.meta import TestPhase
from schemathesis.hook_specs import flatmap_case, map_case
from schemathesis.specs.openapi.checks import ignored_auth, positive_data_acceptance
from werkzeug.datastructures import WWWAuthenticate
from werkzeug.test import Client

from hq.domains.control_plane.models import ApprovalRequest, ProviderConnection
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.api.tests.tokens import ISSUER, _token
from hq.platform.application import agent_access, pins
from hq.platform.application.answers.reading import record_filter
from hq.platform.application.capabilities import CapabilitySpec, capability_spec
from hq.platform.application.command_fields import Describe
from hq.platform.application.held_answer import HELD
from hq.platform.application.input_errors import takes
from hq.platform.application.integration_specs import STALE_WRITE_KEYWORD
from hq.platform.application.integration_testing import override_integration_graph
from hq.platform.application.integrations import compile_integration_graph
from hq.platform.application.linked_accounts import bind_sign_in, sign_in_subject
from hq.platform.application.outward_links import offered_links
from hq.platform.application.plugins import records_of
from hq.platform.application.refusal_codes import Code
from hq.platform.application.resources import resource_registry
from hq.platform.application.sealed_secrets_testing import SEAL_PUBLIC_KEY
from hq.platform.application.section_declarations import load
from hq.platform.application.security import API_INTERFACE, cli_principal, host_capabilities
from hq.platform.application.stored_columns import ROW_RULES
from hq.platform.core import seeds
from hq.platform.core.example_estate import agents
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.testing import ROLE_GROUPS, resolving, thrown_away
from hq.platform.core.tests.shards import share

from .in_process import DOCUMENT, LOOPBACK, UNCOMPRESSED, InProcessAPITestCase

# Schemathesis's own phases, as its runner and pytest plugin build them: the
# document's examples, the coverage cases its checks of headers, methods and
# media types judge, and the fuzzed cases of both modes.
PHASES = (HypothesisTestMode.EXAMPLES, HypothesisTestMode.COVERAGE, HypothesisTestMode.FUZZING)
FUZZING = HypothesisTestMode.FUZZING.value
# The agent acts for a person, the estate's owner, so a capability that keeps
# something of a person's is reachable as well as one a machine may hold.
AGENT = "example-properties"
PERSON = "5b1e8c2a-7d3f-4a6e-9b0c-1f2e3d4c5b6a"
# The document's one security scheme, whose requirement lists what a call needs.
BEARER = "bearer"
# How long a signed token is sent again: less than the five minutes it stands.
TOKEN_SECONDS = 240
# What generates and what judges: the configuration Schemathesis reads.
SETTINGS = Path(__file__).with_name("schemathesis.toml")
# How many shares the live operations are exercised in, side by side, each by a worker of its own. With the
# links walk they are four runs of like length, one for each core of the machine CI gives them.
SHARES = 3


def _needs(operation: dict) -> tuple[str, ...]:
    """Every scope the document lists for ``operation``, those only some of its input takes among them."""

    listed = (scope for requirement in operation.get("security", ()) for scope in requirement.get(BEARER, ()))
    return tuple(dict.fromkeys(listed))


def _taking(operation: dict, scope: str) -> dict[str, bool]:
    """The input that makes a call of ``operation`` take ``scope``, where its command asks it of a flag."""

    name = operation.get("x-hq-capability")
    return {flag: True for flag, needed in capability_spec(name).also_takes.items() if needed == scope} if name else {}


def listed(case):
    """The operation the document lists for ``case``'s concrete path, if any:
    the path itself, else the template with the fewest parameters that matches
    it, as a router prefers ``/resources/calendar/{identifier}/`` to
    ``/resources/{name}/{identifier}/``. Only a route that takes a ``{name}``
    stands for others."""

    if "{name}" not in case.operation.path:
        return case.operation
    schema, method = case.operation.schema, case.method.lower()
    matching = [
        path
        for path, item in schema.raw_schema["paths"].items()
        if method in item and re.fullmatch(re.sub(r"\\\{\w+\\\}", "[^/]+", re.escape(path)), case.formatted_path)
    ]
    if not matching:
        return None
    return schema[min(matching, key=lambda path: path.count("{"))][case.method.upper()]


def required(case) -> tuple[str, ...]:
    """The capabilities the document's security requirement says ``case``'s call needs.

    A templated route (``/capabilities/{name}/``) requires none of its own:
    the call it makes is the operation the document lists at that path, when
    it lists one, and needs what that one requires.
    """

    named = listed(case)
    return _needs(case.operation.definition.raw) or (_needs(named.definition.raw) if named is not None else ())


def bearer(scope) -> str:
    """A token an agent holds for the estate's owner, granting ``scope``."""

    return _token(AGENT, sub=PERSON, scope=" ".join(sorted(scope)), **resolving())


class Grant:
    """Schemathesis's auth for each case: the authority its operation declares."""

    def get(self, case, context):
        return bearer({"read", *required(case)})

    def set(self, case, data, context):
        case.headers = {**(case.headers or {}), "Authorization": f"Bearer {data}"}


def _resolved(root: dict, node: dict) -> dict:
    while "$ref" in node:
        _, _, kind, name = node["$ref"].split("/")
        node = {**root["components"][kind][name], **{k: v for k, v in node.items() if k != "$ref"}}
    return node


def example(operation) -> dict[str, str]:
    """The path of the record the document gives as ``operation``'s example, by parameter; none for one it cannot
    name: a route by any ``{name}`` stands for every kind."""

    stated = [_resolved(operation.schema.raw_schema, each) for each in operation.definition.raw.get("parameters", ())]
    return {each["name"]: str(each["example"]) for each in stated if each["in"] == "path" and "example" in each}


def ruled(operation) -> frozenset[str]:
    """The payload fields ``operation`` says are held to rules between its row's columns."""

    root = operation.schema.raw_schema
    body = operation.definition.raw.get("requestBody", {}).get("content", {}).get("application/json", {})
    payload = _resolved(root, _resolved(root, body.get("schema", {})).get("properties", {}).get("payload", {}))
    return frozenset(name for name, field in payload.get("properties", {}).items() if ROW_RULES in field)


def as_issued(context, case):
    """A valid call with each field held to a rule between its row's columns
    at its default, and each value only HQ issues left out or HQ's own.

    The document cannot compare two fields: it says such a rule in words, and
    the default is what every rule allows. Schemathesis's way for a field that
    depends on another is a hook ("Use `flatmap_<part>` when the strategy for
    one field depends on the value of another", ``map_`` where the change is
    deterministic).
    """

    payload = case.body.get("payload") if isinstance(case.body, dict) else None
    if isinstance(payload, dict):
        for name in ruled(case.operation):
            payload.pop(name, None)
    # A stale-write token is a value HQ issued, which no schema draws: a drawn
    # one names no version.
    if isinstance(case.body, dict):
        case.body.pop(STALE_WRITE_KEYWORD, None)
        # So is the workflow instance a press belongs to: a drawn one is no instance, so its press is refused.
        case.body.pop("instance", None)
    # So is a connection a declaration names: a sweep reported it, and a drawn
    # one names none, so the change is refused for want of a connection.
    spec = payload.get("spec") if isinstance(payload, dict) else None
    provider = PROVIDERS.get(payload.get("kind")) if isinstance(payload, dict) else None
    if isinstance(spec, dict) and "connection_ref" in spec and provider is not None:
        reported = ProviderConnection.objects.filter(provider__in=provider.connection_providers)
        spec["connection_ref"] = reported.values_list("connection_ref", flat=True).first() or ""
    # So is a record an import lays over: a drawn slug names none, so a record
    # sent without what creating one needs is refused for want of a stored one.
    if case.operation.path.endswith("/hq.import/") and isinstance(payload, dict):
        for kind in ("projects", "assets"):
            sent = [item for item in payload.get(kind) or () if isinstance(item, dict)]
            stored = load(records_of(kind).model).objects.values_list("slug", flat=True)[: len(sent)]
            for item, slug in zip(sent, stored, strict=False):
                item["slug"] = slug
    # So is a dashboard link a person pins: only one HQ offers is stored.
    pinned = payload.get("keys") if isinstance(payload, dict) and payload.get("kind") == pins.DASHBOARD_LINK else None
    if case.operation.path.endswith(f"/{pins.CHOOSE}/") and isinstance(pinned, list):
        payload["keys"] = [link["href"] for link in offered_links()][: len(pinned)]
    # So is a filter's member (`where[name]`, as sent), which only its kind's
    # records take, as they type it: a query parameter's schema cannot depend
    # on another's value (OAI/OpenAPI-Specification#256), so the document
    # closes `where` to the fields of every kind, and its words say which are
    # a kind's.
    if isinstance(case.query, dict) and case.operation.path.endswith("/reading.records/"):
        kind = case.query.get("kind")
        model = record_filter(kind).model if kind in OBSERVATIONS else None
        case.query = {
            key: value
            for key, value in case.query.items()
            if not key.startswith("where[") or (model is not None and takes(model, key[6:-1], value))
        }
    return case


def names_another(case) -> bool:
    """Whether ``case`` calls a templated route at a path the document lists an operation of its own for."""

    named = listed(case)
    return named is not None and named.path != case.operation.path


def by_name(context, case):
    """A valid call by a templated path that names an operation the document
    lists (``/capabilities/{name}/`` naming ``project.create``) sends what
    that operation takes: OpenAPI cannot tie a body or a query to a path
    parameter, and Schemathesis's way for a part that depends on another is
    ``flatmap`` ("Use `flatmap_<part>` when the strategy for one field depends
    on the value of another")."""

    if not names_another(case):
        return st.just(case)

    def sent(drawn):
        case.body, case.query = drawn.body, drawn.query
        case.headers = {**(case.headers or {}), **(drawn.headers or {})}
        return case

    return listed(case).as_strategy(generation_mode=GenerationMode.POSITIVE).map(sent)


def drawn_by_name(case) -> bool:
    """Whether a valid case of a templated path is one ``by_name`` drew: the
    examples and coverage phases apply no ``flatmap``, so their valid call
    naming a listed operation sends the template's body, which that
    operation's own run judges instead."""

    return not (
        case.meta is not None
        and case.meta.phase.name != TestPhase.FUZZING
        and case.generation_mode.is_positive
        and names_another(case)
    )


@override_settings(
    SEVERINO_SEAL_PUBLIC_KEY=SEAL_PUBLIC_KEY,
    SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True,
    SEVERINO_OIDC_ROLE_GROUPS=ROLE_GROUPS,
)
class APIProperties(InProcessAPITestCase):
    """Each generated operation reaches middleware and the authenticated adapter.

    HQ holds the controller's sealing key and may change public DNS, as a
    deployment set up for what these commands need does. The example
    estate with its updates open holds every record the document gives as an
    example. Each case rolls back what it wrote, and every effect outside the
    database waits for a commit that never comes, so a generated write reaches
    nothing.
    """

    @classmethod
    def setUpTestData(cls):
        with throwaway_media(), seeds.built("app-updates") as owner:
            bind_sign_in(owner, sign_in_subject(ISSUER, PERSON))
            agents.grant(owner, AGENT, {"delegated": True})
        # A held request is read by the agent that asked, so this run's asked for the one the document names.
        asked = resource_registry()[HELD].detail.example
        waiting = ApprovalRequest.objects.filter(state=ApprovalRequest.State.PENDING)
        waiting.filter(pk=asked).update(
            requested_actor=AGENT,
            requested_interface=API_INTERFACE,
            requested_person_key=sign_in_subject(ISSUER, PERSON),
        )
        cls.others = [str(pk) for pk in waiting.exclude(pk=asked).values_list("pk", flat=True)]

    def setUp(self):
        super().setUp()
        # No connection or name lookup leaves the process: a provider is
        # unreachable, as a network that is down answers.
        self.enterContext(
            patch("socket.socket.connect", side_effect=ConnectionRefusedError("No network in API property test"))
        )
        self.enterContext(patch("socket.getaddrinfo", side_effect=gaierror("No network in API property test")))
        self.enterContext(throwaway_media())

    def load(self):
        schema = schemathesis.openapi.from_wsgi(
            DOCUMENT,
            get_wsgi_application(),
            headers={"Authorization": f"Bearer {bearer({'read'})}"},
            environ_overrides=LOOPBACK,
            config=SchemathesisConfig.from_path(SETTINGS),
        )
        # Signed once for each authority while it stands, as a client holds its token.
        schema.auth(refresh_interval=TOKEN_SECONDS, cache_by_key=lambda case, _context: " ".join(required(case)))(Grant)
        # Each shapes a valid call alone. Named from its spec, which reading it loads: hooks.py's own
        # import of the specs is lazy here.
        for name, hook in ((map_case.__name__, as_issued), (flatmap_case.__name__, by_name)):
            schema.hooks.hook(name).apply_to(generation_mode=GenerationMode.POSITIVE)(hook)
        return schema

    def get(self, path, *, scope=()):
        """What HQ answers the agent at ``path``, asked under ``scope`` and the read every call needs."""

        headers = {"Authorization": f"Bearer {bearer({'read', *scope})}", **UNCOMPRESSED}
        answer = Client(get_wsgi_application()).get(path, headers=headers, environ_overrides=LOOPBACK)
        self.assertEqual(answer.status_code, HTTPStatus.OK)
        return answer

    def exercise(self, operation, *, examples=None, after=None):
        config = operation.schema.config
        examples = examples or config.generation_for(operation=operation, phase=FUZZING).max_examples
        # What a read leaves is its derived answers, which the next case finds as the next request does.
        reads = operation.method.upper() == "GET"
        kwargs = {"headers": UNCOMPRESSED, "environ_overrides": LOOPBACK}

        @settings(
            max_examples=examples,
            derandomize=True,
            database=None,
            deadline=None,
            suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
        )
        def run(case):
            if not drawn_by_name(case):
                return
            with thrown_away(keep=reads):
                response = case.call(**kwargs)
                case.validate_response(response, transport_kwargs=kwargs)
                if after is not None:
                    after(case, response)

        # The agent has called before under this authority, as any agent past its first call has, so no
        # case writes who it is.
        self.get(reverse("hq_api:root"), scope=_needs(operation.definition.raw))
        modes = [mode for mode in PHASES if operation.is_testable_in(mode)]
        create_test(operation=operation, test_func=run, config=HypothesisTestConfig(project=config, modes=modes))()

    def reads(self, operation):
        """Holds each answer of a read: it tells of no request another agent waits on, and the read of the record
        the document gives as its example finds it."""

        record = example(operation)
        if not record and "{identifier}" in operation.path and "{name}" not in operation.path:
            self.finds_the_first(operation)
        found = []

        def judged(case, response):
            # The audit log is a permission of its own, which tells its holder of every caller's acts.
            if response.status_code == HTTPStatus.OK and set(_needs(operation.definition.raw)) <= {"read"}:
                told = response.text
                self.assertEqual([pk for pk in self.others if pk in told], [])
            asked = {name: unquote(str(value)) for name, value in (case.path_parameters or {}).items()}
            if record and case.generation_mode.is_positive and asked == record:
                self.assertEqual(response.status_code, HTTPStatus.OK, response.text)
                found.append(record)

        self.exercise(operation, after=judged)
        self.assertEqual(bool(found), bool(record))

    def finds_the_first(self, operation):
        """Holds the read of a kind whose records the host may not name (a playbook is its catalog's) to the first
        one its list holds."""

        spec = resource_registry()[operation.definition.raw["x-hq-resource"]]
        first = self.get(operation.path.replace("{identifier}/", ""), scope=_needs(operation.definition.raw))
        case = operation.Case(path_parameters={"identifier": first.json["data"]["items"][0][spec.identifier]})
        headers = {"Authorization": f"Bearer {bearer({'read', *_needs(operation.definition.raw)})}", **UNCOMPRESSED}
        response = case.call(headers=headers, environ_overrides=LOOPBACK)
        case.validate_response(response, excluded_checks=[ignored_auth])
        self.assertEqual(response.status_code, HTTPStatus.OK, response.text)

    def refuses_without(self, operation, scopes):
        """A valid call by a token of every other one of ``scopes`` is refused for each one ``operation`` lists,
        naming it in the refusal and in the challenge a client signs in again by (RFC 6750 section 3.1)."""

        for lacked in _needs(operation.definition.raw):
            case = generate_one(operation.as_strategy(generation_mode=GenerationMode.POSITIVE))
            if taking := _taking(operation.definition.raw, lacked):
                case.body = {**case.body, "payload": {**case.body["payload"], **taking}}
            case.headers = {**(case.headers or {}), "Authorization": f"Bearer {bearer(scopes - {lacked})}"}
            with thrown_away():
                response = case.call(headers=UNCOMPRESSED, environ_overrides=LOOPBACK)
            case.validate_response(response, excluded_checks=[positive_data_acceptance, ignored_auth])
            self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN, response.text)
            error = response.json()["error"]
            self.assertEqual((error["code"], error["details"]["scope"]), (Code.INSUFFICIENT_SCOPE, lacked))
            (sent,) = response.headers["www-authenticate"]
            challenge = WWWAuthenticate.from_header(sent)
            self.assertEqual(challenge.type, "bearer")
            self.assertEqual(challenge.parameters["error"], Code.INSUFFICIENT_SCOPE)
            self.assertEqual(challenge.parameters["scope"], lacked)


class APIPropertyTests(APIProperties):
    def test_generated_authorized_write_and_retry(self):
        """A retried change answers as it first did and runs once: durable idempotency, which no schema states."""

        @dataclass(frozen=True, slots=True)
        class ExampleCommand:
            value: Annotated[str, Describe("Anything to set.")] = ""

        handler = Mock(return_value={"ok": True, "value": "example"})
        spec = CapabilitySpec(
            "example.properties.set",
            "Exercise a generated write.",
            "remote_write",
            "example.write",
            ExampleCommand,
            handler,
            # Homed on a page a domain holds, since every operation stands in one's section.
            home="api_reference:reference",
        )
        graph = compile_integration_graph(capabilities=(spec,), resources=(), connections=())
        with (
            override_integration_graph(graph),
            # The injected capability belongs to no extension, so HQ is told it grants it.
            patch(
                "hq.platform.application.security.operator_capabilities",
                return_value=host_capabilities() | {"example.write"},
            ),
            patch(
                "hq.platform.application.roles.operator_capabilities",
                return_value=host_capabilities() | {"example.write"},
            ),
        ):
            # As the sweep after a release declares the permissions it brings.
            with agents.signing_in_through_pocket_id():
                agent_access.declare(principal=cli_principal())
            operation = self.load()["/api/v2/capabilities/example.properties.set/"]["POST"]

            def retried(case, first):
                if not case.generation_mode.is_positive:
                    if first.status_code >= 400:
                        handler.assert_not_called()
                    return
                second = case.call(headers=UNCOMPRESSED, environ_overrides=LOOPBACK)
                self.assertEqual(second.content, first.content)
                if first.status_code == HTTPStatus.NOT_FOUND:
                    # A drawn workflow instance names none, so the call never ran and is refused again.
                    handler.assert_not_called()
                    return
                self.assertEqual(second.headers["idempotency-replayed"], ["true"])
                handler.assert_called_once()

            def reset(case, response):
                retried(case, response)
                handler.reset_mock()

            self.exercise(operation, examples=6, after=reset)


@tag("heavy")
class _LiveOperations(APIProperties):
    """A share of the operations the document declares, each held to its contract. The shares together
    hold every one, each in a test class of its own, which the runner's workers take side by side."""

    share = (1, 1)

    def test_every_live_operation_keeps_its_contract(self):
        schema = self.load()
        expected = {
            value["operationId"]
            for path in schema.raw_schema["paths"].values()
            for method, value in path.items()
            if method in {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
        }
        # Schemathesis excludes the schema-serving operation itself.
        self.assertEqual(self.get(DOCUMENT).json, schema.raw_schema)
        covered = {schema.raw_schema["paths"][DOCUMENT]["get"]["operationId"]}
        self.assertTrue(self.others)
        scopes = {
            scope for path in schema.raw_schema["paths"].values() for each in path.values() for scope in _needs(each)
        }
        operations = [result.ok() for result in schema.get_all_operations()]
        # Reads first: a write's cases are rolled back with every answer derived for them, while a read's stay
        # stored, so the writes after it derive only what they moved.
        ordered = sorted(share(operations, __name__, self.share), key=lambda each: each.method.upper() != "GET")
        for operation in ordered:
            with self.subTest(operation=operation.label):
                self.reads(operation) if operation.method.upper() == "GET" else self.exercise(operation)
                self.refuses_without(operation, scopes)
        covered |= {operation.definition.raw["operationId"] for operation in operations}
        self.assertEqual(covered, expected)


# Each share a class of its own, by the name the runner reports it under. The base, whose share is every
# operation, leaves the module, so the loader never runs it beside them.
for _share in range(1, SHARES + 1):
    globals()[f"LiveOperationShare{_share}Tests"] = type(
        f"LiveOperationShare{_share}Tests", (_LiveOperations,), {"share": (_share, SHARES)}
    )
del _LiveOperations, _share
