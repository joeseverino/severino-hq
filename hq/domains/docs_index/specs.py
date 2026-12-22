"""The documentation's commands and resource, declared on its domain in application/domains.py."""

from typing import override

from django.db.models import Q, QuerySet

from hq.domains.docs_index import services as documentation
from hq.domains.docs_index.services import DocumentationItem, DocumentationRow
from hq.platform.application.contracts import Effect
from hq.platform.application.integration_specs import (
    CapabilitySpec,
    DetailRead,
    ListFilter,
    ListRead,
    ListSort,
    ResourceSpec,
)
from hq.platform.application.resources import BoundedQuery, SearchText
from hq.platform.application.search_contracts import SearchDefinition
from hq.platform.application.security import Capability, Principal
from hq.platform.application.sensitivity import untold_docs

from .models import DocumentationRecord


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            documentation.SYNC,
            "",
            Effect.REMOTE_WRITE,
            # Documentation authority alone, so an account allowed to sync docs
            # needs no control-plane authority.
            Capability.SYNC_DOCUMENTATION,
            documentation.DocumentationSyncCommand,
            documentation.sync_documentation,
            subject_resource="documentation",
            also_takes=frozendict(prune_orphans=Capability.PRUNE_DOCUMENTATION),
            label="Update docs from an export",
            verb="Update docs",
        ),
    )


class DocumentationSearch(SearchDefinition):
    """The docs, found only by a reader who may read them."""

    @override
    def untold(self, principal: Principal) -> QuerySet[DocumentationRecord] | None:
        return untold_docs(principal)


class DocumentationQuery(BoundedQuery):
    query: SearchText = None


# Each order the list is read in, the first where none is asked.
SORTS = (
    *ListSort.both("-last_reviewed", "Newest change", "Oldest change"),
    *ListSort.both("doc_id", "ID"),
    *ListSort.both("title", "Title"),
    *ListSort.both("doc_type", "Type"),
    *ListSort.both("environment", "Environment"),
    *ListSort.both("status", "Status"),
    *ListSort.both("sensitivity", "Sensitivity"),
)
FILTERS = (
    ListFilter("status", "Status", DocumentationRecord.Status.choices),
    ListFilter("environment", "Environment", DocumentationRecord.Environment.choices),
    # Writeups and pages are the Content section's, so the list leaves them
    # out until a type or a search asks for them.
    ListFilter(
        "doc_type",
        "Type",
        DocumentationRecord.DocType.choices,
        unasked=~Q(doc_type=DocumentationRecord.DocType.PUBLIC_ARTICLE_DRAFT),
    ),
    ListFilter("sensitivity", "Sensitivity", DocumentationRecord.Sensitivity.choices),
)


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "documentation",
            "Docs",
            "Sensitivity-aware documentation pointers indexed by HQ.",
            Capability.READ,
            listing=ListRead(
                documentation.list_documentation,
                DocumentationQuery,
                DocumentationRow,
                sorts=SORTS,
                filters=FILTERS,
                totals=documentation.list_totals,
            ),
            detail=DetailRead(documentation.get_documentation, DocumentationItem, example="rb-upgrade-containers"),
            identifier="doc_id",
            pass_principal=True,
            search=DocumentationSearch.of(
                DocumentationRecord,
                "doc_id",
                ("system_service", "notes"),
                identifiers=("doc_id", "obsidian_path", "github_path"),
                title_field="title",
                badge_field="doc_id",
                timestamp_field="last_reviewed",
            ),
            web_route="docs_index:list",
        ),
    )
