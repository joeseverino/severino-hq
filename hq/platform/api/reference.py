"""The machine API's OpenAPI document, rendered for the signed-in operator.

A session page, not an API endpoint: it is mounted beside /api/ (the domain
registry's ``hq.api``) and keeps the login redirect every page has.
"""

from typing import Any, override

from django.conf import settings
from django.utils.csp import CSP
from django.utils.decorators import method_decorator
from django.views.decorators.csp import csp_override
from django.views.generic import TemplateView

from hq.config.devtools import without_trusted_types
from hq.platform.api.openapi import document
from hq.platform.application.pages import Page
from hq.platform.application.routes import reverse

# The one page served under a policy of its own, derived from the real one so
# tightening that cannot leave a stale copy here. It differs in two ways:
# - Trusted Types are dropped: the vendored Scalar bundle (static/vendor/scalar)
#   writes strings into innerHTML through Vue and its markdown renderer, and no
#   configuration of it creates only the `hq-fragment` policy.
# - Style elements are admitted inline, with no nonce: CodeMirror inside the
#   bundle writes a <style> that takes a nonce only from `EditorView.cspNonce`,
#   which Scalar never sets and offers no option for, and a nonce in the
#   directive would make browsers ignore 'unsafe-inline'. The page shows only
#   HQ's own registry, so no style here is anyone else's.
# It needs no inline script and no eval, since the bundle sets its zod jitless.
_APPLICATION = settings.SECURE_CSP
POLICY = without_trusted_types(_APPLICATION) | {"style-src-elem": [*_APPLICATION["style-src-elem"], CSP.UNSAFE_INLINE]}


@method_decorator(csp_override(POLICY), name="dispatch")
class ReferenceView(TemplateView):
    page_title = "API"
    template_name = "hq_api/reference.html"

    @override
    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        # The longest path the document serves, in characters: every list of a
        # tag's operations is that wide, so their edges line up (api-reference.css).
        longest = max(map(len, document()["paths"]), default=0)
        return super().get_context_data(
            page=Page(title=self.page_title), document_url=reverse("hq_api:openapi"), longest_path=longest, **kwargs
        )
