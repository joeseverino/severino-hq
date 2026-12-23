"""A command's control is derived from the command: its words, its address,
and who is offered it; and a page that names no capability is never served."""

from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import path, reverse
from django.views import View

from hq.platform.application.command_routes import command_route
from hq.platform.application.lookup import LOOK_UP_NAME
from hq.platform.application.pages import PageAction
from hq.platform.application.resource_capabilities import UPDATE_CAPABILITY
from hq.platform.core.middleware import LoginRequiredMiddleware
from hq.platform.core.testing import operator
from hq_sdk.web import CapabilityRequiredMixin


class HandBuiltControlTests(SimpleTestCase):
    def test_a_link_to_a_page_that_runs_a_command_is_refused(self):
        for url in (
            reverse("control_plane:edit", args=["example-key"]),
            reverse("command", kwargs={"name": LOOK_UP_NAME}),
        ):
            with self.subTest(url), self.assertRaises(ImproperlyConfigured):
                PageAction("Example", url)


class _Runs(View):
    runs = (UPDATE_CAPABILITY,)

    def post(self, request):
        return HttpResponse()


urlpatterns = [
    path("one/", _Runs.as_view(), name="one"),
    path("two/", _Runs.as_view(), name="two"),
]


@override_settings(ROOT_URLCONF=__name__)
class CommandRouteTests(SimpleTestCase):
    def test_two_routes_that_run_one_command_are_refused(self):
        with self.assertRaises(ImproperlyConfigured):
            command_route(UPDATE_CAPABILITY)


class _Unnamed(CapabilityRequiredMixin, View):
    def get(self, _request):
        return HttpResponse()


class UnnamedCapabilityTests(TestCase):
    def test_a_view_that_names_no_capability_is_never_served(self):
        """An extension's view, by the mixin ``hq_sdk.web`` gives it, is refused by the one page gate."""

        request = RequestFactory().get("/example/")
        request.user = operator(username="operator")
        with self.assertRaises(ImproperlyConfigured):
            LoginRequiredMiddleware(lambda _request: HttpResponse()).process_view(request, _Unnamed.as_view(), (), {})
