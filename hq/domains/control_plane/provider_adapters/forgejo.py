"""Forgejo: a git host of the owner's own, which keeps the repository of a
server's sites (docs/Forgejo.md). HQ writes to the one repository its connection
names, with a token no server is given; a server fetches with the other."""

from ..connection_shapes import GIT_REPOSITORY
from ..observations import forgejo as readings
from ..provider_spec import ConnectionKind
from ..works_with import WorksWith

OBSERVATIONS = readings.OBSERVATIONS

CONNECTIONS = {
    "forgejo": ConnectionKind(
        "Forgejo",
        "coarse",
        GIT_REPOSITORY,
        create="A private repository, HQ's own account and its two tokens, which the setup script HQ carries makes.",
        create_url="https://forgejo.org/docs/v15.0/user/authentication/token-scope/",
        address_is="Forgejo's own address, such as https://git.example.com.",
        gives="Your servers' sites, kept in a git repository on your own server.",
    )
}

WORKS_WITH = {
    "forgejo": WorksWith(
        reads={
            "your servers' sites in git": (readings.REPOSITORY_KIND,),
        },
        changes={
            "your servers' sites in git": (readings.REPOSITORY_KIND,),
        },
    ),
}
