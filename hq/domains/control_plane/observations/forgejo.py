"""The reading of the one repository a Forgejo connection names."""

from ..permissions import Forgejo
from .contract import ObservationSpec
from .git_repository import GitRepositoryRecord

REPOSITORY_KIND = "forgejo.repository"


class ForgejoRepositoryRecord(GitRepositoryRecord):
    """The repository at its default branch's head."""


OBSERVATIONS = (
    ObservationSpec(
        REPOSITORY_KIND,
        "forgejo",
        "Forgejo repository",
        ForgejoRepositoryRecord,
        requires=(Forgejo.REPOSITORY_READ,),
        title=lambda record: record.repository,
        console=lambda record: record.url,
    ),
)
