"""What the container standard's examples (``containers.running.EXAMPLES``,
walked in test_standards) cannot say: what a container's declaration excuses,
and the compose change HQ writes for each check it does not meet."""

from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase, tag

from hq.domains.control_plane.observations.public_registry import DigestRecord, ProvenanceRecord
from hq.platform.application.inventory_testing import store
from hq.platform.core import seeds
from hq.platform.core.testing import render

from ..app_update_open import FIX, proposal_of
from ..capabilities import refusal
from ..checks import Standing
from ..containers.facts import runtime_facts
from ..containers.hardening import help_for
from ..containers.running import EXAMPLES, containers, example
from ..containers.standard import STANDARD
from ..images import ImageRef
from ..projection import projection_scope
from ..record_errors import PolicyError, RecordNotFound
from ..standards import INTENDED
from .test_containers import container, estate, running
from .test_estate import device, devices


def runtime(container="web", **fields):
    return {"connection_ref": "example-portainer", "host": "example-box", "container": container, **fields}


KEPT = dict(EXAMPLES.kept)

# What holds an update back where no adopted playbook applies it, as the approval refuses it.
NO_PLAYBOOK = "No adopted playbook applies app updates. Adopt one on Playbooks."


def on_the_host_network(*, nameservers=(), **fields):
    """The web container on its machine's network, listening on ports 53 and 3000."""

    estate()
    devices(device("example-box", addresses=["100.64.0.5"]), nameservers=nameservers)
    store("portainer.container", *[running("web", "example/web:1.0.0") | {"network_mode": "host"}])
    on_host = {**KEPT, "network_mode": "host", "port_bindings": [], "exposed_ports": [53, 3000], **fields}
    store("portainer.runtime", *[runtime("web", **on_host)])
    return next(item for item in containers() if item.running.name == "web")


class StandardTests(TestCase):
    def test_root_with_only_the_capability_its_low_port_takes_is_root_by_necessity(self):
        held = on_the_host_network(cap_drop=["ALL"], cap_add=["NET_BIND_SERVICE"], user="").hardening
        wider = on_the_host_network(cap_drop=["ALL"], cap_add=["CHOWN"], user="").hardening

        self.assertEqual(held.state_of("not-root"), INTENDED)
        self.assertEqual(wider.state_of("not-root"), Standing.UNMET)

    def test_hqs_own_container_is_on_the_host_network_by_design_and_another_is_not(self):
        web = on_the_host_network()
        with mock.patch("hq.platform.application.containers.standard.own_container", return_value=web):
            own = web.hardening

        self.assertEqual(own.state_of("own-network"), INTENDED)
        self.assertEqual(on_the_host_network().hardening.state_of("own-network"), Standing.UNMET)

    def test_a_note_that_docker_is_its_job_excuses_nothing_of_one_that_mounts_no_socket(self):
        container("web", by_design={"no-docker-socket": "Its job is Docker."})
        data, socket, its_directory = (
            {"type": "bind", "source": source, "destination": destination, "read_only": False}
            for source, destination in (
                ("/var/lib/docker/volumes", "/var/lib/docker/volumes"),
                ("/var/run/docker.sock", "/var/run/docker.sock"),
                ("/run/example-socket", "/var/run"),
            )
        )
        for mounts, unmet in (([data, socket], False), ([data, its_directory], False), ([data], True)):
            with self.subTest(mounts=mounts), projection_scope():
                found = on_the_host_network(mounts=mounts).hardening
                self.assertEqual("no-system-path-writable" in {result.check.id for result in found.unmet}, unmet)


CHECKS = {check.id: check for check in STANDARD}
# An image whose base holds no shell, as its provenance names it.
DISTROLESS = DigestRecord(
    digest="sha256:aaa",
    provenance=ProvenanceRecord(materials=("pkg:docker/example/base-distroless@latest",)),
)
# One whose package list names a shell, and one whose publisher attached no list.
SHELLED = DigestRecord(digest="sha256:bbb", packages=("pkg:apk/alpine/busybox@1.36.1-r29",))
UNLISTED = DigestRecord(digest="sha256:ccc")


class HardeningTests(TestCase):
    def test_a_non_root_user_is_offered_where_no_new_privileges_is_waived_or_the_port_is_its_own(self):
        container("web", by_design={"no-new-privileges": "Its program binds port 53 through a file capability."})
        waived = on_the_host_network(user="", cap_drop=["ALL"], security_opt=[]).compose_fix
        bridged = example({**KEPT, "user": "", "exposed_ports": [53]}).compose_fix

        self.assertIn(
            'user: "1000:1000"\n    cap_add:\n      - "NET_BIND_SERVICE"', waived.step(CHECKS["not-root"]).value
        )
        # In a network of its own any user binds a low port.
        self.assertNotIn("cap_add", bridged.step(CHECKS["not-root"]).value)

    def test_a_limit_is_derived_from_what_it_uses_when_that_was_read(self):
        (change,) = example({**KEPT, "memory_limit": 0, "memory_usage": 100 * 1024 * 1024}).compose_fix.changes
        self.assertEqual(change.yaml, "mem_limit: 256m")


class EditTests(TestCase):
    """The edit a proposal commits meets its check without breaking what the
    container did: what it served still reaches it, and what it keeps stays
    its own."""

    def test_off_the_host_network_each_port_it_served_is_published_on_the_machine(self):
        edit = on_the_host_network().compose_fix.edit("own-network")

        self.assertEqual(edit.remove, ("network_mode",))
        self.assertIn('"127.0.0.1:53:53"', edit.set)
        self.assertIn('"127.0.0.1:3000:3000"', edit.set)

    def test_a_user_that_is_not_root_is_given_its_named_volumes_too(self):
        volume = {"type": "volume", "source": "web_data", "destination": "/data", "read_only": False}
        rooted = example({**EXAMPLES.kept, "user": "", "mounts": [volume]})

        (caution,) = rooted.compose_fix.edit("not-root").cautions
        self.assertIn("web_data", caution)

    def test_an_option_docker_added_itself_is_never_written_as_the_file_s(self):
        for shares, kept in (
            ({"pid_mode": "host"}, False),
            ({"ipc_mode": "host"}, False),
            ({"privileged": True}, False),
            ({}, True),
        ):
            with self.subTest(shares):
                item = example({**EXAMPLES.kept, **shares, "security_opt": ["label=disable"]})
                self.assertEqual("label=disable" in item.compose_fix.edit("no-new-privileges").set, kept)

    def test_a_volume_nobody_named_is_called_so(self):
        made_up = "0a1b2c3d" * 8
        volume = {"type": "volume", "source": made_up, "destination": "/data", "read_only": False}
        item = on_the_host_network(mounts=[volume])

        drawn = render("{% facts items=facts %}", facts=runtime_facts(item))
        self.assertIn("Unnamed volume", drawn)
        self.assertNotIn(made_up, drawn)

    def test_a_shell_free_image_with_a_shelled_flavor_is_checked_in_that_flavor(self):
        unchecked = {**EXAMPLES.kept, "healthcheck": False, "port_bindings": []}
        proxy = example(
            unchecked,
            image=ImageRef("quay.io", "oauth2-proxy/oauth2-proxy", "v7.6.0"),
            tag="v7.6.0",
            attested=DISTROLESS,
        )
        agent = example(unchecked, image=ImageRef("docker.io", "portainer/agent", "2.20.0"), attested=DISTROLESS)

        edit = proxy.compose_fix.edit("health-checked")
        self.assertIn('image: "quay.io/oauth2-proxy/oauth2-proxy:v7.6.0-alpine"', edit.set)
        self.assertIn("http://127.0.0.1:4180/ping", edit.set)
        # A probe the image ships that checks something else is no check.
        self.assertIsNone(agent.compose_fix.edit("health-checked"))

    def test_no_command_is_offered_and_a_connection_into_its_project_checks_it(self):
        served = {"port_bindings": [{"container_port": "8080/tcp", "host_ip": "127.0.0.1", "host_port": "8080"}]}
        unchecked = {**EXAMPLES.kept, **served, "healthcheck": False}
        shelled, bare = example(unchecked, attested=SHELLED), example(unchecked, attested=DISTROLESS)

        self.assertIsNotNone(shelled.compose_fix.edit("health-checked"))
        for untold in (bare, example(unchecked, attested=UNLISTED), example(unchecked)):
            self.assertIsNone(untold.compose_fix.edit("health-checked"))
            self.assertTrue(untold.compose_fix.step(CHECKS["health-checked"]).notes)

        sync = replace(bare, called=None, running=bare.running.model_copy(update={"stack": "example"}))
        with (
            mock.patch(
                "hq.platform.application.containers.running.stacks",
                return_value={
                    ("example-box", "web"): "example",
                    ("example-box", "api"): "example",
                },
            ),
            mock.patch(
                "hq.platform.application.machines.connections_inside",
                return_value={("example-box", "api"): (SimpleNamespace(connection_ref="example-api"),)},
            ),
        ):
            self.assertEqual(sync.hardening.state_of("health-checked"), "met")


@tag("walk")
class SeededFixTests(TestCase):
    """Every seeded container's checks offer Fix exactly where HQ can propose
    the change that meets one, and a Fix held back names what frees it."""

    def offered(self) -> list:
        offered = []
        # One page offers all these controls from the same readings.
        with projection_scope():
            for item in containers():
                for check in STANDARD:
                    with self.subTest(container=item.address, check=check.id):
                        fixes = [each for each in help_for(item, check).fixes if getattr(each, "capability", "") == FIX]
                        try:
                            proposal_of(item, check.id)
                        except PolicyError, RecordNotFound:
                            self.assertEqual(fixes, [])
                            continue
                        self.assertTrue(fixes)
                        said = refusal(fixes[0].capability, fixes[0].target)
                        offered.append(said and said.said)
        self.assertTrue(offered)
        return offered

    def test_each_fix_is_live_once_its_applier_is_adopted_and_until_then_held_by_the_step_that_adopts_one(self):
        with seeds.built("app-updates"):
            self.assertEqual(set(self.offered()), {None})
            with mock.patch("hq.platform.application.app_release_runs.operation_registry", return_value={}):
                self.assertEqual(set(self.offered()), {NO_PLAYBOOK})
