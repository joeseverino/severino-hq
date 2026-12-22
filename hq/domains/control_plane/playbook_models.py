"""The playbooks a scan of the automation source proposed, and the catalog a
person adopted from them: what HQ runs, apart from the work it queues."""

from typing import override

from django.db import models

from hq.platform.application.labels import short_commit
from hq.platform.core.stored_json import StoredJSONField
from hq.platform.core.timestamped import TimestampedModel


class SourceProposal(TimestampedModel):
    """What one scan of the automation source found: the procedures its
    repository declares at one commit, as HQ judged them.

    A proposal is never adopted and never runnable; it says what adopting
    that commit would bring. Written by ``automation_sources.propose``, its
    one writer, which ``controller._settle_scan`` calls as the scan's report
    is settled.
    """

    operation = models.OneToOneField("OperationRequest", on_delete=models.CASCADE, related_name="proposal")
    # The repository read, owner/name, as the host's configuration names it,
    # so a move of its default branch is known as this source's.
    repository = models.CharField(max_length=140)
    branch = models.CharField(max_length=200)
    revision = models.CharField(max_length=40)
    verified = models.BooleanField()
    verification_reason = models.CharField(max_length=40)
    author = models.CharField(max_length=39, blank=True)
    # Each procedure as the worker read it with HQ's problems added, every
    # file with its object id, and each path Ansible reads that no setting pins.
    procedures = models.JSONField(default=list)
    files = models.JSONField(default=list)
    unpinned = models.JSONField(default=list)
    # Each machine and privilege profile the worker said it has a login for,
    # which a run is held to when it is asked (``playbook_reach.reached``).
    reaches = models.JSONField(default=list)
    # Set when a person rejects it (``automation_adoption.reject``), so it no
    # longer waits to be decided; who did is the audit row that set it.
    rejected_at = models.DateTimeField(null=True, blank=True)
    # Each playbook whose change a person rejected on its own, by the key its
    # change is named by, so it stays as adopted and waits no more.
    rejected_playbooks = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ("-created_at",)

    @override
    def __str__(self) -> str:
        return f"{self.branch} at {short_commit(self.revision)}"


class AdoptedCatalog(TimestampedModel):
    """The procedures HQ runs, each adopted by a person from what a scan proposed, at the commit it was adopted from.

    The newest row is the catalog every procedure's command is built from. Each
    procedure carries its commit and pinned files, so a pruned proposal leaves
    it whole. Written only by ``automation_adoption.adopt``.
    """

    proposal = models.ForeignKey(SourceProposal, on_delete=models.SET_NULL, null=True, related_name="adoptions")
    branch = models.CharField(max_length=200)
    revision = models.CharField(max_length=40)
    author = models.CharField(max_length=39, blank=True)
    # Each procedure as adopted: its manifest's fields, its inputs, the
    # commit it runs at, the files it runs and the files of that commit no
    # playbook runs, which it may read.
    procedures = StoredJSONField(default=list, load="hq.platform.application.automation_adoption.adopted_procedures")
    # Over the procedures: what every process builds its commands from, and
    # so how it knows its own are current.
    digest = models.CharField(max_length=64, editable=False)

    class Meta:
        ordering = ("-id",)

    @override
    def __str__(self) -> str:
        return f"{self.branch} at {short_commit(self.revision)}"
