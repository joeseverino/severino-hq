"""What the sets of ``seeds`` plant on the example estate for a change HQ
carries out: an app update, a Fix or a release of HQ, left at one step."""

from collections.abc import Callable
from datetime import timedelta
from typing import Any

lazy from django.contrib.auth.base_user import AbstractBaseUser
lazy from django.utils import timezone

lazy from hq.platform.application.app_update_flow import UPDATE as UPDATE_FLOW
lazy from hq.platform.application.dashboard import readable_notifications
lazy from hq.platform.application.derivation_testing import frozen
lazy from hq.platform.application.notifications import set_dismissed
lazy from hq.platform.application.projection import projection_scope
lazy from hq.platform.application.security import web_principal
lazy from hq.platform.core import example_estate
lazy from hq.platform.core.example_estate import firewall_steps, fix_steps, site_steps, update_steps


def approved(ended: str, *, paired: bool = False, built: bool = False) -> Callable[[Any], None]:
    """The example estate with the playbook that applies app updates
    adopted, and its app update approved and ended as ``ended`` says, so its
    container's Upgrade card draws that standing; given ``paired``, its pull
    request moves a second app too; given ``built``, it is the update of the
    app whose image its host builds."""

    def seed(owner: AbstractBaseUser) -> None:
        if built:
            updates(owner)
        else:
            update_steps.opened()
            example_estate.automation.applies_updates(web_principal(owner), (example_estate.names.MACHINE,))
        if ended == update_steps.APPLY_QUEUED:
            example_estate.automation.flushing_cache(web_principal(owner))
        update_steps.approval(owner, ended, paired=paired, built=built)

    return seed


# What ``applied_and_dismissed`` dismisses beside the update it applied: an open problem of a container.
DISMISSED = ("container-image-update",)


def applied_and_dismissed(owner: AbstractBaseUser) -> None:
    """The app update applied (``approved``), and its row and each problem
    of ``DISMISSED`` dismissed, so the pages of what each is about and
    Notifications draw what is left of it."""

    approved("applied")(owner)
    with projection_scope():
        notified = readable_notifications(web_principal(owner))
    rules = (UPDATE_FLOW.name, *DISMISSED)
    set_dismissed(owner, [item["key"] for item in notified if item["rule"] in rules], dismissed=True, current=notified)


def unlisted(owner: AbstractBaseUser) -> None:
    update_steps.opened()
    example_estate.work.unlisted()


def deploying(state: str) -> Callable[[Any], None]:
    """The example estate with HQ's deploy at the controller's stage ``state``
    (``example_estate.work.deploying``), or live given ""."""

    def seed(owner: AbstractBaseUser) -> None:
        example_estate.work.deploying(state)

    return seed


def rehearsal_refused(owner: AbstractBaseUser) -> None:
    example_estate.work.rehearsal_refused()


def unsigned(owner: AbstractBaseUser) -> None:
    example_estate.work.unsigned()


def deploying_next(owner: AbstractBaseUser) -> None:
    example_estate.work.deploying_next()


def updates_out(_owner: AbstractBaseUser | None = None) -> None:
    """The example estate with an update of each app in a state of its own
    (``example_estate.work.update_states``): one open, one merged, one held."""

    example_estate.docker.updates_out()
    example_estate.work.update_opened()
    example_estate.work.update_states(example_estate.docker.OFFERED)


def updates(owner: AbstractBaseUser, on: str = "") -> None:
    """The updates (``updates_out``) applied by a playbook written for its
    machine, the agent's approval of the DNS server's update waiting for a
    person; or, given ``on``, applied only for that other machine, where
    every approval is refused, so none is held."""

    updates_out()
    example_estate.automation.applies_updates(web_principal(owner), (on or example_estate.names.MACHINE,))
    if not on:
        update = example_estate.work.resolver_update(example_estate.docker.OFFERED)
        example_estate.automation.asks_to_approve(update, f"example/{example_estate.work.APPS}")


def released_elsewhere(owner: AbstractBaseUser) -> None:
    """The updates (``updates``), the merged app's released on its machine
    by another playbook, as the applier's last pull there says."""

    updates(owner)
    example_estate.automation.released_elsewhere(web_principal(owner), example_estate.work.MERGED_APP)


def updates_elsewhere(owner: AbstractBaseUser) -> None:
    """The updates (``updates``) applied only by a playbook written for the edge machine."""

    updates(owner, example_estate.names.EDGE)


def opening(at: str) -> Callable[[Any], None]:
    """The update of each app (``updates``), the one Renovate holds asked to
    open and left as ``at`` says (``update_steps.opening``)."""

    def seed(owner: AbstractBaseUser) -> None:
        updates(owner)
        update_steps.opening(owner, at)

    return seed


def login_refused(owner: AbstractBaseUser) -> None:
    """The update of each app (``updates``), on a machine that refused the
    login its apply plays as when the worker last tried it."""

    updates(owner)
    example_estate.automation.logins(refused=example_estate.names.MACHINE)


def checks_running(owner: AbstractBaseUser) -> None:
    updates(owner)
    update_steps.checks_running()


def source_update(owner: AbstractBaseUser) -> None:
    updates(owner)
    example_estate.work.source_update()


def fixing(at: str) -> Callable[[Any], None]:
    """The update of each app (``updates``), and the thumbnailer's Fix
    pressed and left as ``at`` says (``fix_steps.fixing``)."""

    def seed(owner: AbstractBaseUser) -> None:
        updates(owner)
        example_estate.docker.privileged()
        fix_steps.fixing(owner, at)

    return seed


def site_left(at: str) -> Callable[[Any], None]:
    """A minute ago, as ``at`` says, each step as long as one takes: a site published
    (``site_steps.publishing``), or the edge machine behind its folder in git (``site_steps.stands``)."""

    def seed(owner: AbstractBaseUser) -> None:
        steps = site_steps.stands if at in site_steps.STANDS else site_steps.publishing
        if at in site_steps.SETUPS:
            steps = site_steps.with_setup
        with frozen(timezone.now() - timedelta(minutes=1)) as clock:
            steps(owner, at, passes=clock.shift)

    return seed


def path_changed(at: str) -> Callable[[Any], None]:
    """A path of the machine's firewall changed (``firewall_steps.changed``), left as ``at`` says."""

    return lambda owner: firewall_steps.changed(owner, at)


def conflicted(owner: AbstractBaseUser) -> None:
    """The updates (``updates``), the open one in conflict with its base."""

    updates(owner)
    update_steps.conflicted()


# How ``ahead_of_setup`` leaves the setup: waiting for a person, its apply failed, or turned down.
SETUPS = ("ahead-of-setup", "setup-failed", "setup-rejected")


def ahead_of_setup(at: str) -> Callable[[Any], None]:
    """The updated app's update open in the playbooks' repository, which holds
    a setup of two machines left as ``at`` says and changes to an app of each
    and to a third since (``app_ahead_of_setup``)."""

    def seed(owner: AbstractBaseUser) -> None:
        automation, person = example_estate.automation, web_principal(owner)
        automation.app_ahead_of_setup(person)
        example_estate.docker.update_out()
        example_estate.work.update_opened(automation.SOURCE_REPOSITORY.partition("/")[2])
        if at == "setup-failed":
            automation.apply_failed(person)
        elif at == "setup-rejected":
            automation.reject_preview(person, "The journal keeps its size for now.")

    return seed


def setup_changing(owner: AbstractBaseUser) -> None:
    """An update that changes a file its machine's setup reads, that setup in
    sync, and the agent's approval of it waiting for a person."""

    automation = example_estate.automation
    automation.setting_changed(web_principal(owner))
    example_estate.docker.update_out()
    update = example_estate.work.update_opened(automation.SOURCE_REPOSITORY.partition("/")[2], "settings.yaml.j2")
    automation.asks_to_approve(update, automation.SOURCE_REPOSITORY)


def settings_changed(owner: AbstractBaseUser) -> None:
    """An app behind by a setting of its Compose file alone (``automation.setting_changed``)."""

    example_estate.automation.setting_changed(web_principal(owner))


def checks_failed(*, refused: bool = False) -> Callable[[Any], None]:
    def seed(owner: AbstractBaseUser) -> None:
        updates(owner)
        update_steps.checks_failed(refused=refused)

    return seed
