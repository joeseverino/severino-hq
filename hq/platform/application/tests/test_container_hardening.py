"""The compose change HQ writes for a container's unmet checks, and the help on
every container action item: a button, the exact config, or a stated reason."""

from django.test import TestCase, tag

from ..containers.running import containers
from ..containers.standard import STANDARD
from ..projection import projection_scope
from .test_container_standard import KEPT, on_the_host_network, runtime
from .test_containers import container, estate, inventory

CHECKS = {check.id: check for check in STANDARD}


class HardeningTests(TestCase):
    def hardening(self, name="web", **fields):
        estate()
        inventory("portainer.runtime", [runtime(name, **fields)])
        return next(item.hardening for item in containers() if item.running.name == name)

    def test_a_non_root_user_is_offered_where_no_new_privileges_is_waived_or_the_port_is_its_own(self):
        container("web", by_design={"no-new-privileges": "Its program binds port 53 through a file capability."})
        waived = on_the_host_network(user="", cap_drop=["ALL"], security_opt=[]).hardening
        bridged = self.hardening(**{**KEPT, "user": "", "exposed_ports": [53]})

        self.assertIn(
            'user: "1000:1000"\n    cap_add:\n      - "NET_BIND_SERVICE"', waived.step(CHECKS["not-root"]).value
        )
        # In a network of its own any user binds a low port.
        self.assertNotIn("cap_add", bridged.step(CHECKS["not-root"]).value)

    def test_a_limit_is_derived_from_what_it_uses_when_that_was_read(self):
        found = self.hardening(**{**KEPT, "memory_limit": 0, "memory_usage": 100 * 1024 * 1024})

        (change,) = found.changes
        self.assertEqual(change.yaml, "mem_limit: 256m")

    def test_a_documented_health_endpoint_is_used_and_none_is_said(self):
        estate()
        inventory(
            "portainer.container",
            [
                {
                    "name": "grafana",
                    "stack": "grafana",
                    "image": "grafana/grafana:11.0.0",
                    "state": "running",
                    "status": "Up",
                    "host": "example-box",
                    "connection_ref": "example-portainer",
                    "ports": [],
                }
            ],
        )
        inventory(
            "portainer.runtime",
            [
                runtime("grafana", **{**KEPT, "healthcheck": False, "port_bindings": []}),
            ],
        )

        (item,) = containers()
        (change,) = item.hardening.changes
        self.assertIn("http://127.0.0.1:3000/api/health", change.yaml)

        found = self.hardening(**{**KEPT, "healthcheck": False, "port_bindings": []})

        self.assertEqual(found.changes, ())
        (gap,) = found.unwritten
        self.assertEqual(gap.check, "health-checked")
        self.assertTrue(gap.reason)


class EditTests(TestCase):
    """The edit a proposal commits meets its check without breaking what the
    container did: what it served still reaches it, and what it keeps stays
    its own."""

    def test_off_the_host_network_each_port_it_served_is_published_on_the_machine(self):
        edit = on_the_host_network().hardening.edit("own-network")

        self.assertEqual(edit.remove, ("network_mode",))
        self.assertIn('"127.0.0.1:53:53"', edit.set)
        self.assertIn('"127.0.0.1:3000:3000"', edit.set)

    def test_a_user_that_is_not_root_is_given_its_named_volumes_too(self):
        from ..containers.running import EXAMPLES, example

        volume = {"type": "volume", "source": "web_data", "destination": "/data", "read_only": False}
        rooted = example({**EXAMPLES.kept, "user": "", "mounts": [volume]})

        (caution,) = rooted.hardening.edit("not-root").cautions
        self.assertIn("web_data", caution)

    def test_a_shell_free_image_with_a_shelled_flavor_is_checked_in_that_flavor(self):
        from ..containers.running import EXAMPLES, example
        from ..images import ImageRef

        distroless = {"provenance": {"materials": ["pkg:docker/example/base-distroless@latest"]}}
        unchecked = {**EXAMPLES.kept, "healthcheck": False, "port_bindings": []}
        proxy = example(
            unchecked,
            image=ImageRef("quay.io", "oauth2-proxy/oauth2-proxy", "v7.6.0"),
            tag="v7.6.0",
            attested=distroless,
        )
        agent = example(unchecked, image=ImageRef("docker.io", "portainer/agent", "2.20.0"), attested=distroless)

        edit = proxy.hardening.edit("health-checked")
        self.assertIn('image: "quay.io/oauth2-proxy/oauth2-proxy:v7.6.0-alpine"', edit.set)
        self.assertIn("http://127.0.0.1:4180/ping", edit.set)
        # A probe the image ships that checks something else is no check.
        self.assertIsNone(agent.hardening.edit("health-checked"))


class NoShellTests(TestCase):
    """An image with no shell cannot run a check Docker asks of it, so HQ
    offers none, and reads its health from a connection into its project."""

    def test_no_command_is_offered_and_a_connection_into_its_project_checks_it(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest import mock

        from ..containers.running import EXAMPLES, example

        served = {"port_bindings": [{"container_port": "8080/tcp", "host_ip": "127.0.0.1", "host_port": "8080"}]}
        distroless = {"provenance": {"materials": ["pkg:docker/example/base-distroless@latest"]}}
        unchecked = {**EXAMPLES.kept, **served, "healthcheck": False}
        shelled, bare = example(unchecked), example(unchecked, attested=distroless)

        self.assertTrue(shelled.hardening.covers("health-checked"))
        self.assertFalse(bare.hardening.covers("health-checked"))
        self.assertTrue(bare.hardening.step(CHECKS["health-checked"]).notes)

        sync = replace(bare, called=None, running=SimpleNamespace(**{**vars(bare.running), "stack": "example"}))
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
            self.assertEqual(sync.posture.state_of("health-checked"), "met")


@tag("walk")
class SeededFixTests(TestCase):
    """Every seeded container's checks offer Fix exactly where HQ can propose
    the change that meets one, and a Fix held back names what frees it."""

    def walk(self, seed: str) -> list:
        from hq.platform.core import seeds

        from ..app_update_open import FIX, proposal_of
        from ..containers.hardening import help_for
        from ..record_errors import PolicyError, RecordNotFound

        offered = []
        # One page offers all these controls from the same readings.
        with seeds.built(seed), projection_scope():
            for item in containers():
                for check in STANDARD:
                    with self.subTest(seed=seed, container=item.address, check=check.id):
                        press = next(
                            (each for each in help_for(item, check).fixes if getattr(each, "capability", "") == FIX),
                            None,
                        )
                        try:
                            proposal_of(item, check.id)
                        except PolicyError, RecordNotFound:
                            self.assertIsNone(press)
                            continue
                        self.assertIsNotNone(press)
                        offered.append(press)
        self.assertTrue(offered, seed)
        return offered

    def test_with_no_applier_adopted_each_fix_is_held_by_the_step_that_adopts_one(self):
        from ..capabilities import refusal
        from .finding_examples.containers.findings import NO_PLAYBOOK

        for press in self.walk("showcase"):
            self.assertEqual(refusal(press.capability, press.target).said, NO_PLAYBOOK)

    def test_with_the_applier_adopted_each_fix_is_live(self):
        from ..capabilities import refusal

        for press in self.walk("app-updates"):
            self.assertFalse(refusal(press.capability, press.target))
