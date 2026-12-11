"""Typed MCP control plane for Severino HQ."""

from urllib.parse import urljoin

from django.conf import settings


def address() -> str:
    """Where an agent adds HQ's MCP endpoint, under the API resource; empty while it is off."""

    resource = settings.SEVERINO_API_RESOURCE
    return urljoin(resource.rstrip("/") + "/", "mcp/") if resource else ""
