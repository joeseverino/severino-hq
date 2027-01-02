from django.urls import path
from django.views.generic import RedirectView

from hq.platform.application.adoption import ADOPT
from hq.platform.application.app_update_approval import APPLY, APPROVE
from hq.platform.application.app_update_open import FIX, OPEN
from hq.platform.application.approvals import APPROVE as APPROVE_HELD, REJECT as REJECT_HELD
from hq.platform.application.change_flow import UNDO
from hq.platform.application.firewall_change import REMOVE as REMOVE_PATH
from hq.platform.application.integration_specs import ADD as ADD_PATH
from hq.platform.application.repository_forms import RETRY as RETRY_FORM
from hq.platform.application.resource_capabilities import CREATE_CAPABILITY, UPDATE_CAPABILITY
from hq.platform.application.site_loads import APPROVE as APPROVE_CADDYFILE, LOAD
from hq.platform.application.site_publish import AGAIN, PUBLISH, REMOVE, REVIEW
from hq.platform.application.site_servers import rejecting
from hq.platform.core.writes import CommandPress

from . import (
    change_views,
    connection_views,
    controller_views,
    finding_views,
    firewall_views,
    form_views,
    inbound_views,
    machine_views,
    playbook_views,
    resource_form_views,
    service_views,
    site_views,
    tool_views,
    topology_views,
    views,
    visit_views,
)
from .container_views import AppUpdatePressView, ContainerListView
from .models import OperationRequest

app_name = "control_plane"

urlpatterns = [
    # Django's redirect answers a POST too, and a page here takes one only for a command it names.
    path(
        "",
        RedirectView.as_view(pattern_name="control_plane:list", query_string=True, http_method_names=["get", "head"]),
        name="index",
    ),
    # Before <slug:key>, which would otherwise swallow "records" as a resource key.
    path("records/", views.InfrastructureListView.as_view(), name="list"),
    path("findings/", finding_views.FindingsView.as_view(), name="findings"),
    path("findings/rules/", finding_views.FindingRulesView.as_view(), name="finding-rules"),
    path("topology/", topology_views.TopologyView.as_view(), name="topology"),
    path("providers.json", views.ProviderSchemaView.as_view(), name="providers"),
    # Before <slug:key>, which would otherwise swallow "services" as a resource
    # key. The hostname converter is <str:> rather than <slug:> because a
    # hostname has dots in it and a slug does not.
    path("services/", service_views.ServiceListView.as_view(), name="services"),
    path(
        "connections/",
        connection_views.ConnectionListView.as_view(),
        name="connections",
    ),
    path("connections/read/", connection_views.ReadNowView.as_view(), name="read_now"),
    # Before <slug:key>, which would otherwise swallow "events" as a resource key.
    path("events/", inbound_views.InboundEventListView.as_view(), name="events"),
    # Before <slug:key>: the controller's own page.
    path("controller/", controller_views.ControllerView.as_view(), name="controller"),
    # Before <slug:key>, like the rest: an open page asking for its own readings.
    path("visit/", visit_views.VisitRefreshView.as_view(), name="visit"),
    path(
        "approvals/<uuid:approval_id>/approve/",
        CommandPress.as_view(submits=APPROVE_HELD, success_url_name="notifications"),
        name="approval_approve",
    ),
    path(
        "approvals/<uuid:approval_id>/reject/",
        CommandPress.as_view(submits=REJECT_HELD, success_url_name="notifications"),
        name="approval_reject",
    ),
    # Before <slug:key>, which would otherwise swallow "tools" as a resource key.
    path("tools/", tool_views.ToolsView.as_view(), name="tools"),
    path("machines/", machine_views.MachineListView.as_view(), name="machines"),
    path("tailnet/", machine_views.TailnetView.as_view(), name="tailnet"),
    # Before <slug:key>, which would otherwise swallow a machine name.
    path("machines/<str:name>/", machine_views.MachineDetailView.as_view(), name="machine"),
    path(
        "machines/<str:server>/firewall/",
        firewall_views.FirewallPathView.as_view(variants=(ADD_PATH,)),
        name="firewall_add",
    ),
    path(
        "machines/<str:server>/firewall/<slug:name>/",
        firewall_views.FirewallPathView.as_view(),
        name="firewall_path",
    ),
    path(
        "machines/<str:server>/firewall/<slug:name>/remove/",
        firewall_views.PathPress.as_view(submits=REMOVE_PATH, success_url_name="control_plane:machines"),
        name="firewall_remove",
    ),
    path(
        "services/<str:key>/pin/",
        service_views.ServicePinView.as_view(),
        name="service_pin",
    ),
    path(
        "services/<str:key>/move/",
        service_views.ServiceMoveView.as_view(),
        name="service_move",
    ),
    # Before <str:hostname>, which would otherwise swallow "new" as a name.
    path(
        "services/forms/<path:repository>/<str:form>/",
        form_views.RepositoryFormView.as_view(variants=("", RETRY_FORM)),
        name="repository_form",
    ),
    path("services/publish/", site_views.SitePublishView.as_view(), name="site_publish"),
    path(
        "services/publish/again/",
        change_views.AskedPress.as_view(
            submits=PUBLISH, success_url_name="control_plane:services", variants=(UNDO, AGAIN), asks="Publish {} again?"
        ),
        name="site_press",
    ),
    path(
        "services/remove/",
        change_views.AskedPress.as_view(
            submits=REMOVE, success_url_name="control_plane:services", variants=("", UNDO, AGAIN), asks="Remove {}?"
        ),
        name="site_remove",
    ),
    path(
        "services/sites/<str:server>/load/",
        change_views.QueuedPress.as_view(submits=LOAD, success_url_name="control_plane:services"),
        name="sites_load",
    ),
    path(
        "services/caddyfiles/<path:repository>/approve/",
        change_views.AskedPress.as_view(
            submits=APPROVE_CADDYFILE,
            success_url_name="control_plane:services",
            of="servers",
            variants=("", REVIEW),
            asks="Approve {}'s Caddy files?",
            note=lambda read: rejecting(read["repository"]),
        ),
        name="caddyfiles_approve",
    ),
    path("new/", resource_form_views.ResourceFormView.as_view(submits=CREATE_CAPABILITY), name="create"),
    path("services/<str:hostname>/", service_views.ServiceDetailView.as_view(), name="service"),
    path("adopt/<str:hostname>/", resource_form_views.AdoptView.as_view(), name="adopt"),
    path(
        "app-updates/<path:repository>/<int:number>/<str:head_sha>/approve/",
        AppUpdatePressView.as_view(submits=APPROVE),
        name="app_update_approve",
    ),
    path(
        "app-updates/<path:repository>/<str:app>/<str:head_sha>/apply/",
        AppUpdatePressView.as_view(submits=APPLY),
        name="app_update_apply",
    ),
    path(
        "app-updates/<path:repository>/<str:app>/open/",
        AppUpdatePressView.as_view(submits=OPEN),
        name="app_update_open",
    ),
    path(
        "containers/<str:address>/hardening/<str:check>/fix/",
        AppUpdatePressView.as_view(submits=FIX),
        name="container_fix",
    ),
    # One specific record rather than everything a hostname answers with. A
    # container has no hostname at all, so it is unreachable from the route
    # above and would otherwise be adoptable only through the API.
    path(
        "adopt/record/<str:kind>/<str:token>/",
        CommandPress.as_view(submits=ADOPT, success_url_name="control_plane:list"),
        name="adopt_record",
    ),
    path("containers/", ContainerListView.as_view(), name="containers"),
    # Before <slug:key>, which would otherwise swallow "playbooks" as a resource key.
    path("playbooks/", playbook_views.PlaybooksView.as_view(), name="playbooks"),
    path(
        "playbooks/proposals/<int:proposal>/adopt/", playbook_views.ProposalAdoptView.as_view(), name="playbooks_adopt"
    ),
    path(
        "playbooks/proposals/<int:proposal>/reject/",
        playbook_views.ProposalRejectView.as_view(),
        name="playbooks_reject",
    ),
    path("<slug:key>/", views.InfrastructureDetailView.as_view(), name="detail"),
    path("<slug:key>/edit/", resource_form_views.ResourceFormView.as_view(submits=UPDATE_CAPABILITY), name="edit"),
    path("<slug:key>/remove/", views.ResourceRemoveView.as_view(), name="remove"),
    path(
        "<slug:key>/reconcile/",
        views.OperationView.as_view(action=OperationRequest.Action.RECONCILE),
        name="reconcile",
    ),
    path(
        "<slug:key>/renew/",
        views.OperationView.as_view(action=OperationRequest.Action.RENEW),
        name="renew",
    ),
    # Lifecycle verbs, one route each. The view takes its action from the URL,
    # so a verb is a route and a phrase rather than another view doing what this
    # one already does.
    path(
        "<slug:key>/restart/",
        views.OperationView.as_view(action=OperationRequest.Action.RESTART),
        name="restart",
    ),
    path(
        "<slug:key>/start/",
        views.OperationView.as_view(action=OperationRequest.Action.START),
        name="start",
    ),
    path(
        "<slug:key>/stop/",
        views.OperationView.as_view(action=OperationRequest.Action.STOP),
        name="stop",
    ),
    path(
        "<slug:key>/approve-routes/",
        views.OperationView.as_view(action=OperationRequest.Action.APPROVE_ROUTES),
        name="approve_routes",
    ),
    path(
        "<slug:key>/certificate.pem",
        views.CertificateDownloadView.as_view(),
        name="certificate_download",
    ),
    path(
        "<slug:key>/report.json",
        views.ResourceReportDownloadView.as_view(),
        name="report_download",
    ),
]
