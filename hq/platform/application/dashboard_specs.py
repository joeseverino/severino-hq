"""The dashboard's commands and the notifications it leads with."""

from pydantic import Field, create_model

from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
from hq.platform.core.demo_mode import showing_demo

from . import dashboard_reads, derived_reads, glance, glance_refresh, notifications, pins
from .appearance import SET_THEME, ThemeCommand, set_theme
from .contracts import Effect
from .demo import SET_DEMO, DemoCommand, set_demo
from .domains import notifying_domains
from .findings.told import NOTIFICATION
from .freshness import READ_AGAIN
from .infrastructure import managed
from .integration_specs import ON_ITS_PAGE, CapabilitySpec, Kept, ListRead, ResourceSpec
from .labels import capfirst
from .plugins import ATTENTION_ORDER
from .record_needs import SWITCHED_ON
from .resources import BoundedQuery, HeldText, one_of
from .security import Capability

# What an item of Notifications' list keeps where its caller names no field.
ITEM_ROW = ("severity", "source", "title", "gist", "action", "url", "since", "doing", "dismissed")


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        # A person's own arrangement of HQ, kept by that person or an agent
        # they signed in (security.NEEDS_A_PERSON), and the dashboard's shared
        # settings: none of it reaches a spec or the controller.
        CapabilitySpec(
            pins.PIN,
            "Pin something so it sorts first for you, or unpin it.",
            Effect.REMOTE_WRITE,
            Capability.PIN_FAVORITES,
            pins.PinCommand,
            pins.pin,
            execution_notes=("Pin it last among your pins of its type, or unpin it.",),
            label="Pin or unpin an item",
            verb="Pin",
            # A domain's own head, where a pin is a favorite.
            variants=(("on", f"☆ Add to {pins.FAVORITES}"), ("off", f"★ {capfirst(pins.FAVORITE)}")),
            reached_from=ON_ITS_PAGE,
        ),
        CapabilitySpec(
            pins.MOVE,
            "Move one of your pins past its neighbor.",
            Effect.REMOTE_WRITE,
            Capability.PIN_FAVORITES,
            pins.MoveCommand,
            pins.move_pin,
            execution_notes=("Swap it with the pin above or below, leaving the rest in place.",),
            label="Move a pin",
            reached_from=ON_ITS_PAGE,
        ),
        CapabilitySpec(
            pins.CHOOSE,
            "Choose exactly which things of one type you pin.",
            Effect.REMOTE_WRITE,
            Capability.PIN_FAVORITES,
            pins.ChooseCommand,
            pins.choose,
            execution_notes=("Unpin what is not chosen and pin what is new, keeping the order of the rest.",),
            label="Choose pinned items",
            reached_from="dashboard",
            # The dashboard's own choice of its links, beside them.
            variants=((pins.DASHBOARD_LINK, "Edit"),),
        ),
        CapabilitySpec(
            notifications.DISMISS,
            "Dismiss notifications until they get worse or change.",
            Effect.REMOTE_WRITE,
            Capability.DISMISS_NOTIFICATIONS,
            notifications.DismissCommand,
            notifications.dismiss,
            execution_notes=(
                "Dismiss each named row as it was drawn.",
                "Dismiss each named item as Notifications holds it now.",
            ),
            label="Dismiss notifications",
            verb="Dismiss",
            variants=((notifications.ALL, "Dismiss all"),),
            reached_from="notifications",
        ),
        CapabilitySpec(
            notifications.RESTORE,
            "",
            Effect.REMOTE_WRITE,
            Capability.DISMISS_NOTIFICATIONS,
            notifications.RestoreCommand,
            notifications.restore,
            label="Restore notifications",
            verb="Restore",
            reached_from="notifications",
        ),
        CapabilitySpec(
            glance.DASHBOARD_SETTINGS,
            "Set the dashboard's weather location and panel names.",
            Effect.REMOTE_WRITE,
            Capability.ARRANGE_DASHBOARD,
            glance.DashboardSettingsCommand,
            glance.save_dashboard_settings,
            keeps=Kept(glance.stored_settings),
            execution_notes=(
                "Refuse a weather location that is not a latitude and longitude in range.",
                "Name an unnamed panel by its default.",
            ),
            label="Save dashboard settings",
        ),
        CapabilitySpec(
            glance.DASHBOARD_MACHINE,
            "",
            Effect.REMOTE_WRITE,
            Capability.ARRANGE_DASHBOARD,
            glance.DashboardMachineCommand,
            glance.select_dashboard_machine,
            managed(MACHINE_KIND),
            needs=(SWITCHED_ON,),
            label="Show a machine on the dashboard",
            verb="Show on dashboard",
            wants="show {target} on the dashboard",
            variants=(("on", "Show on dashboard"), ("off", "Remove from dashboard")),
            state=glance.dashboard_machine_selected,
        ),
        CapabilitySpec(
            SET_THEME,
            "Choose whether your pages are light, dark, or follow the system.",
            Effect.REMOTE_WRITE,
            Capability.SET_PREFERENCES,
            ThemeCommand,
            set_theme,
            execution_notes=("Set the theme rather than cycle it, so asking twice changes nothing.",),
            label="Choose a theme",
        ),
        CapabilitySpec(
            SET_DEMO,
            "Show stand-in values in place of real ones in this browser, or the real ones again.",
            Effect.REMOTE_WRITE,
            Capability.SHOW_DEMO,
            DemoCommand,
            set_demo,
            execution_notes=("Set the mode rather than cycle it, so asking twice changes nothing.",),
            label="Show or hide demo data",
            variants=(("on", "Show demo data"), ("off", "Show real data")),
            state=showing_demo,
        ),
        CapabilitySpec(
            glance_refresh.DASHBOARD_REFRESH,
            "",
            Effect.READ_REQUEST,
            Capability.MANAGE_INFRASTRUCTURE,
            glance_refresh.DashboardRefreshCommand,
            glance_refresh.request_dashboard_refresh,
            execution_notes=("Ask only for panels a controller has a way to read.",),
            label="Refresh the dashboard",
            verb=READ_AGAIN,
        ),
        CapabilitySpec(
            glance_refresh.DASHBOARD_REFRESH_STALE,
            "",
            Effect.READ_REQUEST,
            Capability.MANAGE_INFRASTRUCTURE,
            glance_refresh.DashboardRefreshCommand,
            glance_refresh.request_stale_panel_refresh,
            execution_notes=("Ask once for each panel that is due, readable and not already asked for.",),
            label="Refresh due readings",
        ),
    )


def notification_query() -> type[BoundedQuery]:
    """Notifications' narrowing: a severity Notifications holds, and a domain that raises
    items, as this composition declares them."""

    sources = notifying_domains()
    return create_model(
        "NotificationQuery",
        __base__=BoundedQuery,
        query=(HeldText, ""),
        severity=(
            one_of(ATTENTION_ORDER) | None,
            Field(default=None, description="Only the items this urgent; absent, every item."),
        ),
        source=(
            one_of(sources) | None,
            Field(default=None, description="Only the items from this section; absent, every section's."),
        ),
    )


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "notifications",
            "Notifications",
            "What needs doing, from every part of HQ.",
            Capability.READ,
            listing=ListRead(
                derived_reads.list_notifications, notification_query(), NOTIFICATION.shape, fields=ITEM_ROW
            ),
            web_route="notifications",
            pass_principal=True,
        ),
        ResourceSpec(
            "dashboard",
            "Dashboard",
            "What needs doing: the figures, the cards and a page of notifications, most urgent first.",
            Capability.READ,
            # Each item whole, with the steps that resolve it.
            listing=ListRead(dashboard_reads.read_dashboard, dashboard_reads.GlanceQuery, NOTIFICATION.shape),
            web_route="dashboard",
            pass_principal=True,
        ),
    )
