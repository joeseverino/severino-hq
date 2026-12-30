"""What one of the host's own sections is declared with, as an extension is by
its manifest (``host_sections`` declares them)."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any, NamedTuple

from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string

from .plugins import NavigationItem, PluginIntegration
from .records.declaration import Records
lazy from .security import Principal

# Order bands. Below HOST_ORDER_FLOOR is reserved for extension-supplied
# domains, so an installed extension leads the bar ahead of the host's own
# sections: the surfaces an operator opens daily are the ones a private
# extension provides, and the host's registries sit behind them. The host does
# not know which extensions exist, only that they sort first.
HOST_ORDER_FLOOR = 100
# Machinery, not work. Anything an operator consults only when something has
# already gone wrong sorts after every section that holds actual work,
# including sections added later by an extension.
HOST_ORDER_MACHINERY = 900


class Mount(NamedTuple):
    """Where a domain's URL configuration hangs off the root."""

    prefix: str
    urlconf: str


@dataclass(frozen=True, slots=True)
class DomainDescriptor:
    """A host section's whole declaration.

    ``id`` is stable and dotted so it can key attribution on surfaces that
    compose host and extension domains together, matching the shape a
    ``PluginManifest`` id already has. ``apps`` reach ``INSTALLED_APPS`` and
    ``mounts`` the root URL configuration; neither file lists a domain itself.
    """

    id: str
    label: str
    # What the section is for, in a sentence a reader of HQ's machine contract
    # reads under its name (the API document's tag).
    description: str = ""
    navigation: tuple[NavigationItem, ...] = ()
    integration: PluginIntegration = PluginIntegration()
    apps: tuple[str, ...] = ()
    mounts: tuple[Mount, ...] = ()
    records: Records | None = None
    # What each host it measures served, as a ``module:attribute`` taking the
    # hostnames and ``days``: the machine, service and topology pages ask it
    # through ``domains.host_traffic``.
    traffic: str = ""
    # What it derives from a sweep just stored, as a ``module:attribute``
    # taking the reading kinds the sweep held and the principal it ran as.
    swept: str = ""
    # The act of HQ's own that is, as a ``module:attribute`` naming its operation; "" for part of the sweep's.
    swept_as: str = ""
    # What it draws on the dashboard beside the calendar, a ``module:attribute``
    # taking its reader as ``principal`` and answering a ``page_body.Section``.
    panel: str = ""
    # What it hands a pass to read by, each a key of ``sweep_verdict.SweepPlan``
    # and the ``module:attribute`` that answers it.
    planned: tuple[tuple[str, str], ...] = ()
    # The host's permissions that are only for it, beside those its ``records``
    # derive: granted while it is there (``security.host_capabilities``).
    permissions: tuple[str, ...] = ()
    # Whether a person may switch it off (``section_choice``), with every
    # other optional section of its menu group.
    optional: bool = False

    @property
    def switch(self) -> str:
        """The menu group whose switch it leaves and comes back with; "" for one always there."""

        return self.navigation[0].group if self.optional else ""

    def __post_init__(self) -> None:
        if self.optional and not (self.navigation and self.navigation[0].group):
            raise ImproperlyConfigured(f"{self.id} is optional, so it stands in the menu group it is switched with.")
        # The band below the floor is the extensions', which this repository
        # cannot see; an ungrouped item renders inline and may lead.
        for item in self.navigation:
            if item.group and item.order < HOST_ORDER_FLOOR:
                raise ImproperlyConfigured(
                    f"{self.id}'s {item.route!r} is ordered {item.order}, in the extensions' band below "
                    f"{HOST_ORDER_FLOOR}."
                )


def load(reference: str) -> Any:
    """What a ``module:attribute`` reference in a declaration names."""

    module, separator, attribute = reference.partition(":")
    if not separator:
        raise ValueError(f"Reference {reference!r} must use module:attribute.")
    return import_string(f"{module}.{attribute}")


def provider(reference: str) -> Callable[[], Any]:
    """Keep host declarations import-lazy while storing typed callables."""

    if ":" not in reference:
        raise ValueError(f"Provider {reference!r} must use module:attribute.")

    def provide() -> Any:
        return load(reference)()

    return provide


def declared(reference: str) -> partial[Any]:
    """What a ``module:attribute`` reference names, loaded once it is asked."""

    return partial(load, reference)


@dataclass(frozen=True, slots=True)
class Viewed:
    """A host provider whose answer depends on what its reader may read.

    Its function takes the reader as ``principal``. Asked with none, it
    refuses rather than answer for no one, so a figure the reader may not see
    is never run on their behalf.
    """

    reference: str

    def __call__(self) -> Any:
        raise ImproperlyConfigured(f"{self.reference} answers for a reader; ask it through provided().")

    def viewed(self, principal: Principal) -> Any:
        return load(self.reference)(principal=principal)


# What each nav group is for, by the name its items give it; a group an
# extension adds says so in its manifest (``PluginManifest.navigation_groups``).
NAVIGATION_GROUPS = {
    "Projects": "What gets made: the projects, their documentation and the repositories behind them.",
    "Web": "The public site and what it publishes, the messages it receives and how it is read.",
    "Business": "The company ledger: expenses, receipts, assets and the reports drawn from them.",
    "Infrastructure": "The live systems HQ manages, and the machines and services they run on.",
    "System": "HQ's own machinery: its connections and the controller that reads them, its runs, its audit log, its "
    "agents, this API and HQ itself.",
}
