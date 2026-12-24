"""Tailnet policy names, as the machines they stand for.

A policy names a device by an alias for one of its addresses (``hosts``), a tag
or its owner. An alias resolves through the address to the machine the catalog
says answers there; one machine's aliases (its IPv4 and IPv6 addresses) are one
link with both names in its title, and a machine's own name links to it. A tag
lists its devices; users and unresolved names stay as the policy writes them.
"""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Annotated

from .describe import Describe
from .entity_links import EntityLink, entity_link
lazy from .machines import machine_index
lazy from .tables import Cell, codes
lazy from .tailnet import policy


@dataclass(frozen=True, slots=True)
class PolicyName:
    """One name as a policy writes it, and the entity it stands for if any."""

    text: Annotated[str, Describe("A name as the policy writes it, such as a tag, a group or an address.")]
    link: Annotated[EntityLink | None, Describe("The machine it stands for; null when it names none HQ knows.")] = None


class PolicyNames:
    """Resolves policy names against the machine index and one read of the policy."""

    def __init__(self, hosts: dict | None = None):
        self._hosts = dict(policy().hosts if hosts is None else hosts)

    def machine_at(self, address: str) -> str:
        found = machine_index().at(str(address).partition("/")[0])
        return found.name if found else ""

    def machine_for(self, name: str) -> str:
        """The machine a policy name stands for, an alias through its address; "" for none."""

        text = str(name)
        if text in self._hosts:
            return self.machine_at(self._hosts[text])
        found = machine_index().named(text)
        return found.name if found else ""

    def of(self, names: Iterable[str]) -> tuple[PolicyName, ...]:
        """Each name, with the aliases of one machine folded into one link."""

        found: list[PolicyName] = []
        by_machine: dict[str, tuple[int, EntityLink]] = {}
        for name in names:
            text = str(name)
            owner = self.machine_for(text)
            if not owner:
                found.append(PolicyName(text))
                continue
            if owner in by_machine:
                index, link = by_machine[owner]
                link = replace(link, title=f"{link.title}, {text}")
                by_machine[owner] = index, link
                found[index] = replace(found[index], link=link)
                continue
            link = replace(entity_link("machine", owner, label=text), title=text)
            by_machine[owner] = len(found), link
            found.append(PolicyName(text, link))
        return tuple(found)

    def addresses(self, addresses: Iterable[str]) -> tuple[PolicyName, ...]:
        """Addresses, each as the machine answering there with the address."""

        found = []
        for address in addresses:
            text = str(address)
            owner = self.machine_at(text)
            found.append(
                PolicyName(
                    text,
                    entity_link("machine", owner, label=f"{owner} ({text})") if owner else None,
                )
            )
        return tuple(found)


def names_said(names: Iterable[PolicyName]) -> Cell:
    """Names on one line, each a machine it stands for, else as written."""

    return codes(each.link or each.text for each in names)


def tagged(devices: dict, names: PolicyNames) -> dict[str, tuple[EntityLink, ...]]:
    """Each tag, and the machines of the devices carrying it."""

    found: dict[str, list[EntityLink]] = {}
    for device in devices.values():
        owner = next(
            (owner for address in device.addresses if (owner := names.machine_at(address))),
            "",
        )
        link = entity_link("machine", owner) if owner else None
        for tag in device.tags or ():
            if link is not None and link not in found.setdefault(tag, []):
                found[tag].append(link)
    return {tag: tuple(links) for tag, links in found.items()}
