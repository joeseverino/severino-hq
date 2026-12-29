"""Root URL configuration for Severino HQ."""

from importlib import import_module

from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.urls import URLPattern, include, path  # noqa: TID251 - the one module that mounts what each declares
from mozilla_django_oidc.views import OIDCLogoutView

from hq.platform.application.agent_access import SET_AGENT_ACCESS, SET_AGENT_BLOCK
from hq.platform.application.agent_devices import APPROVE_AGENT_DEVICE, BLOCK_AGENT_DEVICE
from hq.platform.application.appearance import SET_THEME
from hq.platform.application.denials import REFUSED_CREDENTIALS
from hq.platform.application.github_account import DISCONNECT
from hq.platform.application.host_sections import HOST_DOMAINS
from hq.platform.application.notifications import DISMISS, PRESS_EACH, RESTORE
from hq.platform.application.plugins import installed_plugins
from hq.platform.application.section_choice import SET_SECTION
from hq.platform.core.agent_guide import AddAgentView
from hq.platform.core.command_views import CommandView, commands
from hq.platform.core.csp_views import csp_report
from hq.platform.core.dashboard_views import (
    DashboardGlanceSettingsView,
    DashboardGlanceStaleView,
    DashboardGlanceView,
    DashboardLinkChoiceView,
    DashboardView,
)
from hq.platform.core.demo_mode import stored_values
from hq.platform.core.dev_sign_in import scratch_sign_in
from hq.platform.core.github_views import GitHubCallbackView, GitHubConnectView
from hq.platform.core.health_views import health_live, health_ready
from hq.platform.core.live import stream as live_stream
from hq.platform.core.notification_views import (
    NotificationCountView,
    NotificationDismissalView,
    NotificationOriginView,
    NotificationsView,
)
from hq.platform.core.oidc import HANDSHAKE
from hq.platform.core.oidc_logout import backchannel_logout
from hq.platform.core.passkey_views import PasskeyView
from hq.platform.core.speculation import rules_document
from hq.platform.core.static import root_icon
from hq.platform.core.views import (
    AddressFragmentLookUpView,
    AddressLookUpView,
    AgentGrantView,
    AgentPolicyView,
    AvatarView,
    ConnectionPageView,
    DemoModeView,
    DesignView,
    HQView,
    PublicAddressView,
    SearchView,
    ThrottledLoginView,
)
from hq.platform.core.write_bounds import NOTHING, Bound, writes
from hq.platform.core.writes import CommandPress, PressEach


def public(urlconf: str, first: Bound, *rest: Bound):
    """``include(urlconf)`` with every route in it answering without a session, and writing under its bounds.

    For a mount whose views are someone else's (the SSO handshake) or carry
    their own credential (the bearer-token API), where the exemption is a fact
    about the whole mount rather than one view.
    """

    module = import_module(urlconf)
    for pattern in module.urlpatterns:
        if not isinstance(pattern, URLPattern):
            raise TypeError(f"{urlconf} nests an include; mark its views instead.")
        writes(first, *rest)(login_not_required(pattern.callback))
    return include(module)


# The prefix of each mount that leaves with its menu group's switch, by that
# group (``routes.urlconf_in_force``).
SWITCHED = {mount.prefix: each.switch for each in HOST_DOMAINS if each.switch for mount in each.mounts}

urlpatterns = [
    path("health/live/", health_live, name="health_live"),
    path("health/ready/", health_ready, name="health_ready"),
    # Where the browser reports a policy it refused to follow. The path is in
    # the policy itself, so it is taken from the same setting the policy is
    # built from rather than written twice.
    path(
        settings.SEVERINO_CSP_REPORT_PATH.lstrip("/"),
        csp_report,
        name="csp_report",
    ),
    path(
        settings.LOGIN_URL.lstrip("/"),
        ThrottledLoginView.as_view(),
        name="login",
    ),
    path(
        "accounts/logout/",
        # Signing out writes only for the session it ends.
        writes(NOTHING)(login_not_required(stored_values()(OIDCLogoutView.as_view()))),
        name="logout",
    ),
    path("oidc/", public("mozilla_django_oidc.urls", HANDSHAKE)),
    # Beside the library's handshake, outside its urlconf: the provider's own server posts here.
    path("oidc/backchannel-logout/", backchannel_logout, name="oidc_backchannel_logout"),
    path("passkey/", PasskeyView.as_view(), name="passkey"),
    path("speculation-rules.json", rules_document, name="speculation_rules"),
    path("live/", live_stream, name="live"),
    path("favicon.ico", root_icon("img/favicon.ico")),
    path("apple-touch-icon.png", root_icon("img/apple-touch-icon.png")),
    path("apple-touch-icon-precomposed.png", root_icon("img/apple-touch-icon.png")),
    path("", DashboardView.as_view(), name="dashboard"),
    path("notifications/", NotificationsView.as_view(), name="notifications"),
    path("notifications/count/", NotificationCountView.as_view(), name="notification_count"),
    path("notifications/origin/", NotificationOriginView.as_view(), name="notification_origin"),
    path(
        "notifications/dismiss/",
        NotificationDismissalView.as_view(submits=DISMISS),
        name="notifications_dismiss",
    ),
    path("notifications/press-each/<str:name>/", PressEach.as_view(), name=PRESS_EACH),
    path(
        "notifications/restore/",
        NotificationDismissalView.as_view(submits=RESTORE),
        name="notifications_restore",
    ),
    path("demo/", DemoModeView.as_view(), name="demo_mode"),
    path(
        "agent-access/",
        CommandPress.as_view(submits=SET_AGENT_ACCESS, success_url_name="dashboard"),
        name="agent_access",
    ),
    path("theme/", CommandPress.as_view(submits=SET_THEME, success_url_name="dashboard"), name="theme"),
    path("avatar/<str:digest>/", AvatarView.as_view(), name="avatar"),
    path("agents/", AgentPolicyView.as_view(), name="agent_policy"),
    path("agents/add/", AddAgentView.as_view(), name="agent_add"),
    path(
        "agents/block/",
        CommandPress.as_view(submits=SET_AGENT_BLOCK, success_url_name="agent_policy"),
        name="agent_block",
    ),
    path("agents/grants/<str:client_id>/", AgentGrantView.as_view(), name="agent_grant"),
    path(
        "agents/agent-devices/approval/",
        CommandPress.as_view(submits=APPROVE_AGENT_DEVICE, success_url_name="agent_policy"),
        name="agent_device_approval",
    ),
    path(
        "agents/agent-devices/block/",
        CommandPress.as_view(submits=BLOCK_AGENT_DEVICE, success_url_name="agent_policy"),
        name="agent_device_block",
    ),
    path("connection/", ConnectionPageView.as_view(), name="connection"),
    path("github/connect/", GitHubConnectView.as_view(), name="github_connect"),
    path("github/callback/", GitHubCallbackView.as_view(), name="github_callback"),
    path(
        "github/disconnect/",
        CommandPress.as_view(submits=DISCONNECT, success_url_name="connection"),
        name="github_disconnect",
    ),
    path("hq/", HQView.as_view(), name="hq_self"),
    path("hq/sections/", CommandPress.as_view(submits=SET_SECTION, success_url_name="hq_self"), name="hq_sections"),
    path("design/", DesignView.as_view(), name="design"),
    path("design/<path:shelf>/", DesignView.as_view(), name="design"),
    path(
        "connection/address/",
        PublicAddressView.as_view(),
        name="tool_public_address",
    ),
    path("connection/address/look-up/", AddressFragmentLookUpView.as_view(), name="address_look_up"),
    path("connection/address/look-up/again/", AddressLookUpView.as_view(), name="address_look_up_again"),
    path(
        "dashboard/links/",
        DashboardLinkChoiceView.as_view(),
        name="dashboard_links",
    ),
    path(
        "dashboard/glance/",
        DashboardGlanceView.as_view(),
        name="dashboard_glance",
    ),
    path("dashboard/glance/stale/", DashboardGlanceStaleView.as_view(), name="dashboard_glance_stale"),
    path(
        "dashboard/glance/settings/",
        DashboardGlanceSettingsView.as_view(),
        name="dashboard_glance_settings",
    ),
    path("search/", SearchView.as_view(), name="search"),
    path("commands/", commands, name="commands"),
    path("commands/<str:name>/", CommandView.as_view(), name="command"),
    path("api/", public("hq.platform.api.urls", REFUSED_CREDENTIALS)),
    # Every host domain's own URL configuration, where its declaration mounts it.
    *(path(mount.prefix, include(mount.urlconf)) for descriptor in HOST_DOMAINS for mount in descriptor.mounts),
    # Each installed extension's, at the prefix its manifest declares.
    *(path(plugin.url_prefix, include(plugin.urlconf)) for plugin in installed_plugins() if plugin.urlconf),
]

# Not routed at all off the scratch server (config/devtools.py).
if settings.SEVERINO_SCRATCH_ACCOUNT:
    urlpatterns.append(path("dev/sign-in/<str:token>/", scratch_sign_in, name="scratch_sign_in"))

handler403 = "hq.platform.core.error_views.permission_denied"
handler404 = "hq.platform.core.error_views.page_not_found"
handler500 = "hq.platform.core.error_views.server_error"
