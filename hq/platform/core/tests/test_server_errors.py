"""An unhandled error is kept under the request id its 500 page prints, and read there by an operator only."""

import time
from unittest import mock

from django.apps import apps
from django.http import HttpResponse, JsonResponse
from django.test import Client, TestCase, override_settings
from django.urls import path

from hq.config.urls import urlpatterns as site_urls
from hq.platform.application import roles
from hq.platform.application.markup_testing import elements, text, texts
from hq.platform.application.record_errors import RecordNotFound
from hq.platform.application.role_choices import Role
from hq.platform.application.security import AuthorizationError, Principal, mcp_principal
from hq.platform.core.testing import READER, operator, person

handler500 = "hq.platform.core.error_views.server_error"


class ExampleFailure(RuntimeError):
    pass


def broken(request):
    raise ExampleFailure("The example view failed.")


def waiting(request):
    for _ in range(3):
        time.sleep(0)
    return HttpResponse("answered")


def composed(request):
    """Three sources of notifications that raise: two the same error, one another."""

    from hq.platform.application.plugins import gather_notifications

    def raising(error):
        def provider():
            raise error

        return provider

    sources = (
        ("example.one", "Example one", raising(ExampleFailure("The example store is gone."))),
        ("example.two", "Example two", raising(ExampleFailure("The example store is gone."))),
        ("example.three", "Example three", raising(ValueError("The example reading has no date."))),
    )
    gathered = gather_notifications((source_id, label, provider, ()) for source_id, label, provider in sources)
    return JsonResponse({entry["finding"].said: entry["finding"].primary.url for entry in gathered})


urlpatterns = [
    path("example/broken/", broken),
    path("example/composed/", composed),
    path("example/waiting/", waiting),
    *site_urls,
]


def _kept():
    return apps.get_model("core", "ServerError").objects


def _get_resource(name, identifier, principal: Principal):
    from hq.platform.mcp import services
    from hq.platform.mcp.identity import set_principal

    with set_principal(principal):
        return services.get_resource(name, identifier)


@override_settings(ROOT_URLCONF=__name__)
class ServerErrorTests(TestCase):
    def setUp(self):
        self.client = Client(raise_request_exception=False)
        self.user = operator(self.client, username="example-operator")

    def _fail(self, client=None):
        response = (client or self.client).get("/example/broken/?token=example-secret")
        self.assertEqual(response.status_code, 500)
        (code,) = texts(response, "code")
        return response, code.rstrip(".")

    def test_an_unhandled_error_is_kept_under_the_id_its_page_prints(self):
        response, request_id = self._fail()

        kept = _kept().get()
        self.assertEqual(kept.request_id, request_id)
        self.assertEqual((kept.method, kept.path), ("GET", "/example/broken/"))
        self.assertEqual(kept.user, self.user)
        self.assertTrue(kept.exception.endswith("ExampleFailure"))
        self.assertIn("The example view failed.", kept.traceback)
        self.assertNotIn("example-secret", kept.traceback + kept.path)
        # The page links the error to an operator, who reads it there and over MCP.
        (link,) = (a.attrs["href"] for a in elements(response, "a") if a.words.rstrip(".") == request_id)
        page = self.client.get(link)
        self.assertEqual(page.status_code, 200)
        self.assertIn("The example view failed.", text(page))
        read = _get_resource("server_errors", request_id, mcp_principal())
        self.assertEqual(read["request_id"], request_id)
        self.assertIn("ExampleFailure", read["traceback"])

    def test_each_failure_of_a_composed_read_is_kept_once_and_opened_from_its_item(self):
        opened = self.client.get("/example/composed/").json()

        self.assertEqual(_kept().count(), 2)
        self.assertEqual({said.partition(": ")[0] for said in opened}, {"2 sections", "Example three"})
        for said, url in opened.items():
            with self.subTest(said=said):
                self.assertIn(said.partition(": ")[2], text(self.client.get(url)))

    @override_settings(SEVERINO_STRICT_REQUESTS=False)
    def test_a_served_page_that_waits_is_answered_and_the_wait_kept_with_where_it_was(self):
        response = self.client.get("/example/waiting/")

        self.assertEqual((response.status_code, response.content), (200, b"answered"))
        kept = _kept().get()
        self.assertIn("/example/waiting/ tried time.sleep", kept.message)
        self.assertIn("in waiting\n    time.sleep(0)", kept.traceback)

    def test_a_viewer_and_a_reader_agent_are_refused_the_error(self):
        _, request_id = self._fail()
        viewer = Client(raise_request_exception=False)
        roles.assign(person(viewer, username="example-viewer"), Role.VIEWER)

        # The viewer's own 500 prints its id unlinked, and the kept error's page refuses them.
        viewed, own_id = self._fail(viewer)
        self.assertFalse([a for a in elements(viewed, "a") if a.words.rstrip(".") == own_id])
        self.assertEqual(viewer.get(f"/errors/{request_id}/").status_code, 403)
        self.assertEqual(viewer.get("/errors/").status_code, 403)
        with self.assertRaises(AuthorizationError):
            _get_resource("server_errors", request_id, READER)

    def test_an_error_that_cannot_be_kept_leaves_the_500_as_it_was(self):
        with mock.patch.object(
            apps.get_model("core", "ServerError"), "save", side_effect=RuntimeError("example store down")
        ):
            response, request_id = self._fail()

        self.assertIn(f"Its request id is {request_id}.", text(response))
        self.assertFalse(_kept().exists())
        with self.assertRaises(RecordNotFound):
            _get_resource("server_errors", request_id, mcp_principal())


class PruneTests(TestCase):
    def test_only_the_newest_kept_are_kept(self):
        from hq.platform.core.server_errors import KEPT, prune

        model = apps.get_model("core", "ServerError")
        model.objects.bulk_create(
            model(error_id=f"{n:032x}", request_id=f"{n:032x}", exception="ExampleFailure", traceback="")
            for n in range(KEPT + 3)
        )

        prune()

        kept = set(model.objects.values_list("request_id", flat=True))
        self.assertEqual(kept, {f"{n:032x}" for n in range(3, KEPT + 3)})
