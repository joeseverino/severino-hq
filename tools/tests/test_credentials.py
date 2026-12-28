"""The credential tasks against a fake API, op and gh: nothing leaves the machine.

Every mint a case runs is held to one thing first: no secret reaches stdout, an
argument list, an address or a message.
"""

import io
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import httpx2
from django.test import SimpleTestCase, tag

from tests.mise_tasks import body, mise_tasks
from tools import credentials
from tools.credentials import Call, OnePassword, Programs, Refused, Session, https
from tools.task import Usage

ROOT = Path(__file__).resolve().parents[2]
BOOTSTRAP = "bootstrap-secret-0123456789"
MINTED = "minted-secret-9876543210"
EXCHANGED = "exchanged-token-555"
CF_API = "https://api.example.test"
TS_API = "https://ts.example.test"

GROUPS = [
    {"id": "g-acct-settings", "name": "Account Settings Read", "scopes": ["com.cloudflare.api.account"]},
    {"id": "g-acct-analytics", "name": "Account Analytics Read", "scopes": ["com.cloudflare.api.account"]},
    {"id": "g-registrar", "name": "Registrar Domains Read", "scopes": ["com.cloudflare.api.account"]},
    {"id": "g-zone-settings", "name": "Zone Settings Read", "scopes": ["com.cloudflare.api.account.zone"]},
    {"id": "g-zone-analytics", "name": "Analytics Read", "scopes": ["com.cloudflare.api.account.zone"]},
    {"id": "g-tokens-read", "name": "API Tokens Read", "scopes": ["com.cloudflare.api.user"]},
    {"id": "g-zone-settings-write", "name": "Zone Settings Write", "scopes": ["com.cloudflare.api.account.zone"]},
]
USER = "com.cloudflare.api.user.user-1"
ACCOUNT = "com.cloudflare.api.account.abc123"
TOKEN_ID = "0123456789abcdef0123456789abcdef"
# An existing token as Token Details answers (iam_token_base): one account
# policy and one on the account's zones, limited to a range, expiring.
HELD = {
    "id": TOKEN_ID,
    "name": "hq-observer",
    "status": "active",
    "issued_on": "2026-01-01T00:00:00Z",
    "not_before": "2026-01-01T00:00:00Z",
    "expires_on": "2027-01-01T00:00:00Z",
    "condition": {"request_ip": {"in": ["192.0.2.0/24"], "not_in": ["192.0.2.7/32"]}},
    "policies": [
        {
            "id": "p-account",
            "effect": "allow",
            "resources": {ACCOUNT: "*"},
            "permission_groups": [{"id": "g-acct-settings", "name": "Account Settings Read"}],
        },
        {
            "id": "p-zones",
            "effect": "allow",
            "resources": {ACCOUNT: {"com.cloudflare.api.account.zone.*": "*"}},
            "permission_groups": [{"id": "g-zone-settings", "name": "Zone Settings Read"}],
        },
    ],
}
ANSWERS = {
    ("GET", f"{CF_API}/user/tokens/permission_groups"): {"success": True, "result": GROUPS},
    ("GET", f"{CF_API}/user/tokens/verify"): {"success": True, "result": {"id": "boot-1", "status": "active"}},
    ("GET", f"{CF_API}/user/tokens/boot-1"): {
        "success": True,
        "result": {
            "id": "boot-1",
            "policies": [{"effect": "allow", "resources": {USER: "*"}, "permission_groups": []}],
        },
    },
    ("POST", f"{CF_API}/user/tokens"): {
        "success": True,
        "result": {"id": "tok-1", "expires_on": "2030-01-01T00:00:00Z", "value": MINTED},
    },
    ("GET", f"{CF_API}/user/tokens/{TOKEN_ID}"): {"success": True, "result": HELD},
    ("PUT", f"{CF_API}/user/tokens/{TOKEN_ID}"): {"success": True, "result": {"id": TOKEN_ID}},
    ("POST", f"{TS_API}/oauth/token"): {"access_token": EXCHANGED},
    ("POST", f"{TS_API}/tailnet/-/keys"): {"id": "client-1", "key": MINTED, "keyType": "client"},
}
ITEM = {
    "id": "item-1",
    "fields": [
        {"id": "username", "label": "username", "value": "old-id"},
        {"id": "credential", "label": "credential", "value": "old-secret"},
        {"id": "c", "label": "connection_ref", "value": "example-api"},
    ],
}
KNOWN = ("Account Settings Read (account)", "Account Analytics Read (account)")
KNOWN += ("Registrar Domains Read (account)", "Zone Settings Read (zone)")


class Api:
    """Canned answers by method and URL; every call recorded."""

    def __init__(self) -> None:
        self.calls: list[Call] = []

    def __call__(self, call: Call):
        self.calls.append(call)
        return ANSWERS.get((call.method, call.url), {"success": False, "errors": [{"message": "unexpected request"}]})


class Commands:
    """op and gh: each command and its stdin recorded; ``item edit`` keeps the template it is piped."""

    def __init__(self, answers: dict[tuple[str, ...], str] | None = None) -> None:
        self.answers = answers or {}
        self.argv: list[list[str]] = []
        self.stdin: list[str] = []
        self.edited: dict | None = None

    def __call__(self, command, *, input=None, **_kwargs):
        self.argv.append(command)
        self.stdin.append(input or "")
        if command[:3] == ["op", "item", "get"]:
            return subprocess.CompletedProcess(command, 0, json.dumps(ITEM), "")
        if command[:3] == ["op", "item", "edit"]:
            self.edited = json.loads(input)
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[0] == "ssh-keygen":
            Path(command[-1]).write_text("example private key\n")
        for prefix, answer in self.answers.items():
            if tuple(command[: len(prefix)]) == prefix:
                return subprocess.CompletedProcess(command, 0, answer, "")
        return subprocess.CompletedProcess(command, 0, "", "")


def declared_flags(provider: str) -> set[str]:
    """The flags the mint task declares, as the ``usage_*`` names mise sets."""

    usage = body(mise_tasks()[f"mint:{provider}"])
    return {name.replace("-", "_") for name in re.findall(r'#USAGE flag\s+"--([\w-]+)', usage)}


class Run:
    def __init__(self, provider: str, flags: dict[str, str], environ: dict[str, str]) -> None:
        # A case that passes a flag the task does not declare tests nothing mise could hand it.
        undeclared = set(flags) - declared_flags(provider)
        assert not undeclared, f"mint:{provider} declares no {sorted(undeclared)}"
        self.api, self.commands = Api(), Commands()
        out, err = io.StringIO(), io.StringIO()
        base = CF_API if provider == "cloudflare" else TS_API
        session = Session(Usage(flags), environ, base, self.api, out, err)
        self.refused = ""
        try:
            credentials.mint(credentials.PROVIDERS[provider], session, OnePassword(Programs(self.commands)))
        except Refused as refused:
            self.refused = str(refused)
        self.said = f"{out.getvalue()}{err.getvalue()}{self.refused}"
        addresses = [call.url for call in self.api.calls]
        for seen in (self.said, *addresses, *(word for argv in self.commands.argv for word in argv)):
            assert not any(secret in seen for secret in (BOOTSTRAP, MINTED, EXCHANGED)), "a secret was shown"

    def stored(self) -> dict[str, str]:
        assert self.commands.edited is not None, self.said
        return {entry["id"]: entry["value"] for entry in self.commands.edited["fields"]}

    def sent(self, method: str) -> dict:
        """The one body sent by ``method``, a token exchange aside."""

        (call,) = (call for call in self.api.calls if call.method == method and call.json is not None)
        return dict(call.json or {})


def cloudflare(*, token: str = BOOTSTRAP, permissions: tuple[str, ...] = KNOWN, **flags: str) -> Run:
    with tempfile.TemporaryDirectory() as scratch:
        listed = Path(scratch) / "permissions.txt"
        listed.write_text("# a comment\n\n" + "\n".join(permissions) + "\n")
        asked = {"permissions": str(listed), **({} if "token_id" in flags else {"account": "abc123"}), **flags}
        if "token_id" in asked:
            asked["token"] = asked.pop("token_id")
        return Run("cloudflare", asked, {"CLOUDFLARE_BOOTSTRAP_TOKEN": token} if token else {})


def tailscale(environ: dict[str, str] | None = None, **flags: str) -> Run:
    """``mint:tailscale`` with ``flags``, tagging the client tag:example and storing it unless they say."""

    asked = {"tag": "tag:example", "store": SECRET_FIELD, "store_id": ID_FIELD, **flags}
    return Run("tailscale", asked, {"TAILSCALE_BOOTSTRAP_TOKEN": BOOTSTRAP} if environ is None else environ)


SECRET_FIELD, ID_FIELD = "op://Example Vault/item-1/credential", "op://Example Vault/item-1/username"
USER_PERMISSION = "API Tokens Read (user)"


def groups_by_policy(body: dict) -> dict[str, list[str]]:
    return {
        policy.get("id", "new"): sorted(group["id"] for group in policy["permission_groups"])
        for policy in body["policies"]
    }


@tag("source")
class MintTests(SimpleTestCase):
    def test_a_mint_that_cannot_finish_creates_nothing(self):
        """A provider shows a secret once, so one minted and not stored is lost.
        What is wrong in the asking alone is refused before any call."""

        lacks = {
            "a permission no group is named": lambda: cloudflare(
                permissions=("Workers Scripts Read (account)",), store=SECRET_FIELD
            ),
            "a field the item lacks": lambda: cloudflare(store="op://Example Vault/item-1/missing"),
            "a store beside a token that exists": lambda: cloudflare(
                token_id=TOKEN_ID, store=SECRET_FIELD, apply="true"
            ),
        }
        unasked = {
            "no bootstrap token": lambda: cloudflare(token="", store=SECRET_FIELD),
            "a field in a section": lambda: cloudflare(store="op://Example Vault/item-1/section/credential"),
            "a reference to no field": lambda: cloudflare(store="op://Example Vault/item-1"),
            "a reference that is none": lambda: cloudflare(store="item-1"),
            "no bootstrap client": lambda: tailscale(environ={}),
            "a secret with no field for its id": lambda: tailscale(store_id=""),
            "an id and a secret on two items": lambda: tailscale(store_id="op://Other/item-2/username"),
            # Tailscale refuses a client granted devices:core without one.
            "devices:core without a tag": lambda: tailscale(tag="", manages="true"),
        }
        for case, ran in (lacks | unasked).items():
            with self.subTest(case):
                run = ran()
                self.assertTrue(run.refused)
                self.assertEqual([call for call in run.api.calls if call.method != "GET"], [])
                self.assertIsNone(run.commands.edited)
                if case in unasked:
                    self.assertEqual(run.api.calls, [])

    def test_without_a_store_or_apply_nothing_is_changed(self):
        for run in (cloudflare(), tailscale(store="", store_id=""), cloudflare(token_id=TOKEN_ID)):
            self.assertEqual(run.refused, "")
            self.assertEqual({call.method for call in run.api.calls} - {"GET"}, set())

    def test_a_token_is_granted_what_was_asked_where_it_belongs_and_stored_in_its_field_alone(self):
        run = cloudflare(
            permissions=(*KNOWN, USER_PERMISSION),
            expires="2030-01-01",
            allow_ip="'192.0.2.0/24'",
            store=SECRET_FIELD,
        )

        self.assertEqual(run.stored(), {"username": "old-id", "credential": MINTED, "c": "example-api"})
        body = run.sent("POST")
        self.assertEqual(body["expires_on"], "2030-01-01T00:00:00Z")
        self.assertEqual(body["condition"], {"request.ip": {"in": ["192.0.2.0/24"]}})
        self.assertCountEqual(
            [
                (policy["resources"], sorted(g["id"] for g in policy["permission_groups"]))
                for policy in body["policies"]
            ],
            [
                ({ACCOUNT: "*"}, ["g-acct-analytics", "g-acct-settings", "g-registrar"]),
                ({ACCOUNT: {"com.cloudflare.api.account.zone.*": "*"}}, ["g-zone-settings"]),
                # The bootstrap token's own user, and no other.
                ({USER: "*"}, ["g-tokens-read"]),
            ],
        )

    def test_a_client_takes_the_writes_its_connection_declares_and_both_its_fields_are_stored(self):
        from hq.domains.control_plane.connection_kinds import CONNECTION_KINDS

        client = {"TAILSCALE_BOOTSTRAP_CLIENT_ID": "boot-id", "TAILSCALE_BOOTSTRAP_CLIENT_SECRET": BOOTSTRAP}
        for environ, token in ((None, BOOTSTRAP), (client, EXCHANGED)):
            with self.subTest(token=token):
                run = tailscale(environ, manages="true", tag="'tag:example' 'tag:other'")

                self.assertEqual(run.stored(), {"username": "client-1", "credential": MINTED, "c": "example-api"})
                self.assertEqual(run.api.calls[-1].token, token)
                created = run.sent("POST")
                writes = {name.api for name in CONNECTION_KINDS["tailscale"].writes}
                self.assertTrue(writes)
                self.assertLessEqual(writes, set(created["scopes"]))
                self.assertEqual(created["tags"], ["tag:example", "tag:other"])
                self.assertFalse(writes & set(tailscale(environ).sent("POST")["scopes"]))


@tag("source")
class ExtendTests(SimpleTestCase):
    ASKED = ("Account Settings Read (account)", "Zone Settings Read (zone)")

    def test_apply_adds_only_what_the_token_lacks_and_keeps_the_rest_of_it(self):
        body = cloudflare(token_id=TOKEN_ID, permissions=(*KNOWN, USER_PERMISSION), apply="true").sent("PUT")

        held = {key: HELD[key] for key in ("name", "status", "not_before", "expires_on", "condition")}
        self.assertEqual({key: body[key] for key in held}, held)
        self.assertEqual(
            groups_by_policy(body),
            {
                "p-account": ["g-acct-analytics", "g-acct-settings", "g-registrar"],
                "p-zones": ["g-zone-settings"],
                "new": ["g-tokens-read"],
            },
        )
        (user,) = (policy for policy in body["policies"] if "id" not in policy)
        self.assertEqual(user["resources"], {USER: "*"})

        unchanged = cloudflare(token_id=TOKEN_ID, permissions=self.ASKED, apply="true")
        self.assertEqual({call.method for call in unchanged.api.calls}, {"GET"})

    def test_apply_takes_back_a_write_hq_does_not_ask_for_and_keeps_an_extra_read(self):
        zone = {"effect": "allow", "resources": {ACCOUNT: {"com.cloudflare.api.account.zone.*": "*"}}}
        write = {"id": "g-zone-settings-write"}
        policies = [
            HELD["policies"][0],
            {"id": "p-zones", **zone, "permission_groups": [{"id": "g-zone-analytics"}, write]},
            {"id": "p-writes", **zone, "permission_groups": [write]},
        ]
        token = {"success": True, "result": {**HELD, "policies": policies}}
        with mock.patch.dict(ANSWERS, {("GET", f"{CF_API}/user/tokens/{TOKEN_ID}"): token}):
            body = cloudflare(token_id=TOKEN_ID, permissions=self.ASKED, apply="true").sent("PUT")

        # The Read it lacked added, the extra Read kept, the Write gone and its policy with it.
        self.assertEqual(
            groups_by_policy(body),
            {"p-account": ["g-acct-settings"], "p-zones": ["g-zone-analytics", "g-zone-settings"]},
        )

    def test_a_malformed_token_id_reaches_no_address(self):
        for token in ("../tokens", TOKEN_ID.upper(), TOKEN_ID + "0", "tok-1"):
            with self.subTest(token=token):
                run = cloudflare(token_id=token, apply="true")
                self.assertTrue(run.refused)
                self.assertFalse(any(token in call.url for call in run.api.calls))


class HttpsTests(SimpleTestCase):
    """The minting's one HTTP request, its token in a header alone."""

    CALL = Call("POST", f"{TS_API}/oauth", token=BOOTSTRAP, form={"secret": MINTED})

    def sent(self, answer: httpx2.Response | Exception, call: Call = CALL) -> tuple[object, list[httpx2.Request]]:
        requests: list[httpx2.Request] = []

        def handle(request: httpx2.Request) -> httpx2.Response:
            requests.append(request)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch.object(httpx2.HTTPTransport, "handle_request", side_effect=handle):
            try:
                return https(call), requests
            except Refused as refused:
                return refused, requests

    def test_a_redirect_is_the_answer_and_carries_the_token_nowhere_else(self):
        moved = httpx2.Response(302, headers={"Location": "https://elsewhere.example.test/"}, json={"moved": True})

        answer, (request,) = self.sent(moved)

        self.assertEqual(answer, {"moved": True})
        self.assertEqual(request.headers["Authorization"], f"Bearer {BOOTSTRAP}")
        self.assertNotIn(BOOTSTRAP, str(request.url))

    def test_an_api_unreached_or_not_https_is_refused_without_a_secret_in_the_message(self):
        plain = Call("GET", "http://api.example.test/tokens", token=BOOTSTRAP)
        for answer, call, asked in (
            (httpx2.ConnectError("nodename nor servname provided"), self.CALL, 1),
            (httpx2.Response(200, json={}), plain, 0),
        ):
            with self.subTest(call=call):
                refused, requests = self.sent(answer, call)
                self.assertIsInstance(refused, Refused)
                self.assertEqual(len(requests), asked)
                self.assertNotIn(BOOTSTRAP, str(refused))
                self.assertNotIn(MINTED, str(refused))


@tag("source")
class WireGithubAppTests(SimpleTestCase):
    """The App's key and webhook secret go to op and gh on stdin, and to GitHub in a body, alone."""

    SECRET = "webhook-secret-0123456789"
    REFERENCE = "op://Example Vault/example events/GITHUB_WEBHOOK_SECRET"
    KEY = "-----BEGIN PRIVATE KEY-----\nexample\n-----END PRIVATE KEY-----\n"

    def setUp(self):
        self.calls: list[Call] = []

    def wire(self, key: str = KEY, branches: dict[str, str] | None = None, **flags: str) -> tuple[Commands, str]:
        self.commands = Commands(
            {
                ("op", "document", "get"): key,
                ("op", "read", self.REFERENCE): self.SECRET,
                ("op", "read"): key,
                ("gh", "repo", "view"): "example/host\n",
                ("gh", "repo", "deploy-key", "list"): f'[{{"id": 7, "title": "{credentials.DEPLOY_KEY}"}}]',
                **{
                    ("gh", "api", f"repos/example/host/environments/{name}/deployment-branch-policies"): json.dumps(
                        {"branch_policies": [{"name": branch}]}
                    )
                    for name, branch in {"hq-app": "main", "production": "main", **(branches or {})}.items()
                },
            }
        )

        def send(call: Call):
            self.calls.append(call)
            return {"url": (call.json or {})["url"]}

        out = io.StringIO()
        usage = Usage({"vault": "Example Vault", "item": "example app", "client_id": "Iv1.example", **flags})
        credentials.wire_github_app(usage, Programs(self.commands), out, send)
        for secret in (key, self.SECRET):
            self.assertFalse(any(secret in word for argv in self.commands.argv for word in argv))
            self.assertNotIn(secret, out.getvalue())
        return self.commands, out.getvalue()

    def secrets_set(self) -> dict[tuple[str, ...], str]:
        return {
            tuple(argv[3:]): stdin
            for argv, stdin in zip(self.commands.argv, self.commands.stdin, strict=True)
            if argv[:3] == ["gh", "secret", "set"]
        }

    def test_the_key_reaches_main_only_environments_and_no_repository_secret(self):
        self.wire()
        environments = [("--repo", "example/host", "--env", name) for name in ("hq-app", "production")]
        self.assertEqual(
            self.secrets_set(),
            {("HQ_APP_KEY", *each): self.KEY for each in environments}
            | {("HQ_APP_CLIENT_ID", *each): "Iv1.example" for each in environments},
        )

    def test_the_command_runs_as_a_program_of_its_own(self):
        """In a process that has not started Django, unlike every other case here, with what its task sets alone."""

        with tempfile.TemporaryDirectory() as directory:
            for name, answer in (("op", self.KEY), ("gh", '{"branch_policies": [{"name": "main"}]}')):
                stand_in = Path(directory, name)
                stand_in.write_text(f"#!/bin/sh\n[ -t 0 ] || cat >/dev/null\ncat <<'END'\n{answer}\nEND\n")
                stand_in.chmod(0o755)
            named = {"usage_vault": "Example Vault", "usage_item": "example app", "usage_client_id": "Iv1.example"}
            told = dict(each.split("=", 1) for each in mise_tasks()["wire-github-app"]["env"] if "=" in each)
            ran = subprocess.run(
                [sys.executable, "-m", "tools.credentials", "wire-github-app"],
                cwd=ROOT,
                env=told | named | {"PATH": f"{directory}:/usr/bin:/bin"},
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertIn("HQ_APP_KEY and HQ_APP_CLIENT_ID set on hq-app and production", ran.stdout)

    def test_a_new_read_only_key_reads_the_extensions_and_the_last_one_goes(self):
        commands, said = self.wire(extensions="example/ext")
        private = self.secrets_set()[("EXTENSIONS_DEPLOY_KEY", "--repo", "example/host")]
        self.assertEqual(private, "example private key\n")
        self.assertNotIn(private.strip(), said + str(commands.argv))
        self.assertEqual(self.secrets_set()[("EXTENSIONS_REPOSITORY", "--repo", "example/host")], "example/ext")
        keys = [argv[3:] for argv in commands.argv if argv[:3] == ["gh", "repo", "deploy-key"]]
        self.assertEqual([argv[0] for argv in keys], ["list", "add", "delete"])
        self.assertNotIn("--allow-write", keys[1])
        self.assertEqual(keys[2][1], "7")

    def test_what_cannot_be_wired_is_refused_with_nothing_set(self):
        for refused in ({"key": "not a key"}, {"branches": {"production": "*"}}, {"branches": {"hq-app": "example/*"}}):
            with self.subTest(refused), self.assertRaises(Refused):
                self.wire(**refused)
            self.assertEqual(self.secrets_set(), {})
        for host in ({}, {"webhook_host": "events.example.com/elsewhere"}):
            with self.subTest(host=host), self.assertRaises(Refused):
                self.wire(webhook_secret=self.REFERENCE, **host)
            self.assertNotIn(["op", "read", self.REFERENCE], self.commands.argv)
        self.assertEqual(self.calls, [])

    def test_the_webhook_is_set_as_the_app_to_the_workers_github_route(self):
        import jwt
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = private.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        self.wire(key=pem.decode(), webhook_secret=self.REFERENCE, webhook_host="events.example.com")

        routes = json.loads((ROOT / "worker" / "src" / "generated" / "routes.json").read_text())["providers"]
        (path,) = (route["path"] for route in routes if route["provider"] == "github_app")
        (call,) = self.calls
        self.assertEqual((call.method, call.url), ("PATCH", "https://api.github.com/app/hook/config"))
        self.assertEqual(
            call.json,
            {
                "url": f"https://events.example.com{path}",
                "content_type": "json",
                "secret": self.SECRET,
                "insecure_ssl": "0",
            },
        )
        claims = jwt.decode(call.token, private.public_key(), algorithms=["RS256"])
        self.assertEqual(claims["iss"], "Iv1.example")
