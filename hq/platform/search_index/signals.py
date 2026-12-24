from django.db.models.signals import post_delete, post_migrate, post_save
from django.dispatch import receiver

lazy from hq.platform.application.resources import resource_search_definitions

lazy from . import in_place
lazy from .registry import by_model
lazy from .services import index_instance, remove_instance


@receiver(post_save, weak=False)
def update_search_projection(sender, instance, *, raw=False, **kwargs):
    definition = by_model().get(sender)
    if definition is not None and not definition.in_place and not raw:
        index_instance(definition, instance)


@receiver(post_delete, weak=False)
def delete_search_projection(sender, instance, **kwargs):
    definition = by_model().get(sender)
    if definition is not None and not definition.in_place:
        remove_instance(definition, instance)


@receiver(post_migrate, dispatch_uid="hq.search_index.in_place")
def _made_after_migrate(sender, using, **kwargs):
    # Sent once per app after the whole migrate, so every table searched in place exists.
    if sender.name == "hq.platform.search_index":
        in_place.install(resource_search_definitions(), using)
