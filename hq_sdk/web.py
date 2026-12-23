"""For an extension's Django views: name the capability a person must hold to open one, add a
query to an address one links, link one someone else wrote (``web_url``), and give one of
HQ's own pages the address a reader outside HQ opens it at (``site_url``)."""

from django.contrib.auth.mixins import LoginRequiredMixin

from hq.platform.application.site import site_url
from hq.platform.application.url_query import with_query
from hq.platform.application.web_addresses import web_url


class CapabilityRequiredMixin(LoginRequiredMixin):
    """Authenticate a class-based view that names ``required_capability``, which its page reads under beside READ.

    Left empty, the page gate refuses to serve the view rather than read it
    under READ alone.
    """

    required_capability = ""


__all__ = ["CapabilityRequiredMixin", "site_url", "web_url", "with_query"]
