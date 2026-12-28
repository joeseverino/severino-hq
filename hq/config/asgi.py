"""ASGI entrypoint for the HQ web UI and tailnet-only MCP endpoint.

The controller bridge is started from here and served elsewhere: on a private
Unix socket, never on this application's listener.
"""

import asyncio
import contextlib
import os

lazy from asgiref.sync import sync_to_async
lazy from django.conf import settings
lazy from django.core.asgi import get_asgi_application
lazy from starlette.applications import Starlette
lazy from starlette.middleware import Middleware
lazy from starlette.routing import Mount, Route
lazy from starlette_compress import CompressMiddleware

from hq.config.imports import lazily
lazy from hq.config.serve import GRACEFUL_SHUTDOWN_SECONDS
lazy from hq.domains.control_plane import bridge_application
lazy from hq.platform.application import agent_admission, cadence, host_work, switched_on, tokens
lazy from hq.platform.application.security import MCP_INTERFACE, MCP_OPERATION
lazy from hq.platform.core import sign_in_key, unix_server
lazy from hq.platform.core.ahead import keeping
lazy from hq.platform.core.doorway import BoundDoor
lazy from hq.platform.core.network import ForwardedCaller, TrustedNetworkASGI
lazy from hq.platform.core.static import CachedStaticFiles
lazy from hq.platform.mcp.security import MCPBoundary, ResourceMetadata, TailnetGate, metadata_paths
lazy from hq.platform.mcp.server import mcp

# Before any name above is first used, which is when its module loads.
lazily()
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "hq.config.settings")

django_application = get_asgi_application()
# Wrapped, because this mount sits above the Django stack and so never reaches
# the middleware that refuses untrusted callers everywhere else.
# No compressor: the image build compressed each asset once and the mount sends
# that copy.
static_application = TrustedNetworkASGI(CachedStaticFiles(directory=settings.STATIC_ROOT, check_dir=False))


async def admit_agent(bearer: str, source: str):
    """The machine API's own admission, for a bearer that came to /api/mcp/."""

    return await sync_to_async(agent_admission.admit)(bearer, interface=MCP_INTERFACE, source=source)


# Wired only when the machine API is configured. `is_configured` is false when
# `SEVERINO_API_RESOURCE` is empty, and without a resource to check `aud`
# against, a token minted for any other API on the same Pocket ID instance
# would verify here on signature alone. Absent means off, never "accept
# anything", and with no other credential, off means MCP is disabled.
mcp_admission = admit_agent if tokens.is_configured() else None


class StartedOnDemand:
    """An ASGI application built and started by its first request, and stopped with the lifespan.

    The MCP SDK and the tool contract it serves are a large share of the
    process's memory and start time, and most runs (a development server, a
    page pass, a gate) never take an MCP request.
    """

    def __init__(self, serving):
        self._serving = serving
        self._open = False
        self._ready: asyncio.Future | None = None
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    @contextlib.asynccontextmanager
    async def running(self):
        self._open = True
        try:
            yield
        finally:
            self._open = False
            self._stop.set()
            if self._task is not None:
                await self._task
            self._task = self._ready = None
            self._stop = asyncio.Event()

    async def __call__(self, scope, receive, send):
        if not self._open:
            raise RuntimeError("an on-demand application is served only inside the application's lifespan")
        if self._ready is None:
            # No await between the check and these: the first request alone starts it.
            self._ready = asyncio.get_running_loop().create_future()
            self._task = asyncio.create_task(self._serve(self._ready))
        application = await asyncio.shield(self._ready)
        await application(scope, receive, send)

    async def _serve(self, ready: asyncio.Future) -> None:
        # Entered and left in this one task, as a task group inside it requires.
        try:
            async with self._serving() as application:
                ready.set_result(application)
                await self._stop.wait()
        except Exception as error:
            if ready.done():
                raise
            # Every request waiting on the start fails with it, and the next one starts it again.
            ready.set_exception(error)
            self._ready = self._task = None


@contextlib.asynccontextmanager
async def mcp_serving():
    served = mcp.served()
    async with served.sessions.run():
        yield served.application


mcp_on_demand = StartedOnDemand(mcp_serving)
mcp_gate = TailnetGate(
    allowed_hosts=[settings.SEVERINO_SITE_HOST],
    allowed_networks=settings.SEVERINO_MCP_ALLOWED_NETWORKS,
    allowed_origins=settings.SEVERINO_MCP_ALLOWED_ORIGINS,
)
# Beside Django's stack, so its door binds each request here, as the request
# middleware binds Django's.
mcp_application = BoundDoor(
    MCPBoundary(mcp_on_demand, gate=mcp_gate, resource=settings.SEVERINO_API_RESOURCE, admit=mcp_admission),
    interface=MCP_INTERFACE,
    operation=MCP_OPERATION,
)
# Where an MCP client finds the identity provider and the audience to ask it
# for: the API resource's metadata, at the path RFC 9728 derives from it.
mcp_metadata = ResourceMetadata(
    gate=mcp_gate,
    resource=settings.SEVERINO_API_RESOURCE if mcp_admission else "",
    authorization_server=settings.OIDC_ISSUER,
)


@contextlib.asynccontextmanager
async def bridge_serving():
    """The controller's bridge, the automation worker's and the event
    readers', each on its own listener for as long as the web application
    runs.

    Each bridge application is given to its listener and to nothing below: it
    is not a route here, so no network request reaches it. A socket path that
    cannot be served safely stops the process from starting.
    """

    async with contextlib.AsyncExitStack() as listening:
        for served, path in (
            (bridge_application.application, settings.SEVERINO_BRIDGE_SOCKET),
            (bridge_application.worker_application, settings.SEVERINO_AUTOMATION_BRIDGE_SOCKET),
            (bridge_application.events_application, settings.SEVERINO_EVENTS_BRIDGE_SOCKET),
        ):
            if path:
                server = unix_server.serving(served, path, graceful=GRACEFUL_SHUTDOWN_SECONDS)
                await listening.enter_async_context(server)
        yield


@contextlib.asynccontextmanager
async def lifespan(_app):
    async with mcp_on_demand.running(), bridge_serving():
        # What holds the sign-in key, which only the host's signer answers:
        # read before anything derives from it, so no request waits on it.
        await asyncio.to_thread(sign_in_key.read)
        with (
            # Derived answers asked again as their inputs change, so a
            # request finds its answer stored, and then the pages open on HQ
            # told what changed (``core.live``), the controller rung when a
            # pass is due, and what the release left to derive and to read
            # started. Serving waits for none of it. Its first pass is followed
            # by a visit to each listed page, so a reader's first is not the
            # process's: wherever templates are cached, so a server that
            # reloads on each change does not walk them each time.
            keeping(
                (switched_on.HEARD, cadence.RINGS, host_work.SCHEDULED, host_work.LEFT_BY_START),
                visits=settings.TEMPLATE_CACHE,
            ),
            # The identity provider's signing keys, read outside every request.
            tokens.keeping_keys(),
        ):
            yield


MCP_DOOR = "/api/mcp"

application = Starlette(
    routes=[
        # Under the API resource's path, so the one audience covers both
        # machine doors (RFC 8707; the MCP SDK's check_resource_allowed).
        Mount(MCP_DOOR, app=mcp_application),
        *(Route(path, endpoint=mcp_metadata) for path in metadata_paths(mcp_metadata.resource, MCP_DOOR)),
        # Collected assets, on the native async path and before the Django stack.
        Mount(settings.STATIC_URL.rstrip("/"), app=static_application),
        # Each answer in the smallest coding the client takes, an encoded one
        # with its ETag weakened. Brotli at quality 5 beats gzip on size and
        # CPU; Zstandard is off, since the compressor ranks it first and a page
        # is larger in it. BREACH: docs/Security.md.
        Mount("/", app=CompressMiddleware(django_application, zstd=False, brotli_quality=5, gzip_level=6)),  # type: ignore[arg-type]  # django-stubs types a scope as a dict, narrower than what ASGI hands over
    ],
    # The caller's address and scheme, decided once for every route above.
    middleware=[Middleware(ForwardedCaller)],
    lifespan=lifespan,
)
