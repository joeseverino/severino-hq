"""The development servers' application: the production one, on a schema brought up to the code first.

Each reloaded worker migrates before it takes a connection, as the container
does at boot, so no page reads a schema older than the code. On the scratch
server it also logs the sign-in link (core/dev_sign_in.py).
"""

import asyncio
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor

lazy from django.conf import settings
lazy from django.core.management import call_command
lazy from django.db import connection
lazy from django.db.migrations.recorder import MigrationRecorder

lazy from hq.config.asgi import application
lazy from hq.platform.application.routes import reverse
lazy from hq.platform.core.dev_sign_in import mint, scratch_account
lazy from hq.platform.core.health_views import shipped_migrations
lazy from hq.platform.core.outside_requests import connections_of_its_own


def migrate_new() -> None:
    """Apply what the checkout ships and the database has not recorded, by readiness's own measure."""

    applied = set(MigrationRecorder(connection).migration_qs.values_list("app", "name"))
    if not shipped_migrations() <= applied:
        call_command("migrate", interactive=False, verbosity=1)


def sign_in_link() -> str:
    """The scratch server's sign-in link, or "" where none is routed.

    At `localhost`, which the server answers on both loopback stacks
    (tools/dev/serve.py), so a browser that asks for ::1 first loads it too.
    """

    if not settings.SEVERINO_SCRATCH_ACCOUNT:
        return ""
    token = mint(scratch_account())
    return f"http://localhost:{os.environ['UVICORN_PORT']}{reverse('scratch_sign_in', args=[token])}"


def prepared() -> str:
    """The schema migrated, then the sign-in link, on a thread Django did not start, so its connection is its own."""

    with connections_of_its_own():
        migrate_new()
        return sign_in_link()


class Announced:
    """An ASGI application that says the ``link`` that opens it once its startup is complete."""

    def __init__(self, app, link: str):
        self.app = app
        self.link = link

    async def __call__(self, scope, receive, send):
        if scope["type"] != "lifespan":
            return await self.app(scope, receive, send)

        async def sent(message):
            await send(message)
            if message["type"] == "lifespan.startup.complete":
                # Queued behind the server's own start, which the message just
                # released, so this is the last line.
                asyncio.get_running_loop().call_soon(lambda: print(f"Open: {self.link}", file=sys.stderr, flush=True))

        return await self.app(scope, receive, sent)


def migrated_application():
    """The ASGI application, once ``prepared`` has run.

    Uvicorn calls a factory inside its running event loop, where Django
    refuses a query, so the migration runs on a thread of its own while the
    worker waits for it, and its failure stops the worker.
    """

    # Loaded first, since loading it sets Django up for the query.
    served = application
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="migrate") as pool:
        link = pool.submit(prepared).result()
    if not link:
        return served
    # The link stays the last line said: no host program waits for these.
    logging.getLogger("severino.host").setLevel(logging.WARNING)
    return Announced(served, link)
