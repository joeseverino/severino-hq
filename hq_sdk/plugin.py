"""For declaring an extension: its manifest, navigation, and the integration HQ calls for each surface."""

from hq.platform.application.plugins import (
    PLUGIN_API_VERSION,
    DashboardPlace,
    NavigationGroup,
    NavigationItem,
    PluginIntegration,
    PluginManifest,
    card_figures,
    installed_plugins,
    plugin_attention_items,
    plugin_dashboard_sections,
    plugin_overviews,
)

__all__ = [
    "PLUGIN_API_VERSION",
    "DashboardPlace",
    "NavigationGroup",
    "NavigationItem",
    "PluginIntegration",
    "PluginManifest",
    "card_figures",
    "installed_plugins",
    "plugin_attention_items",
    "plugin_dashboard_sections",
    "plugin_overviews",
]
