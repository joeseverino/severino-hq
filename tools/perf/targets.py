"""The servers a report measures, each started, signed in to and stopped by its own block.

`Scratch` is a checkout's `mise run dev:scratch`, seeded with a named data set
(hq/platform/core/seeds.py); `Image` is a built image, run as
image:verify:healthy runs it and seeded the same way. Each signs in with `manage.py dev_session`, the session
dev:scratch hands a developer, and stops everything it started however the
block ends: a server runs in a process group of its own, which goes whole.
"""

import contextlib
import json
import os
import re
import signal
import socket
import subprocess
import time
from pathlib import Path

from hq.config import serve
from hq.platform.application import http_read
from tools.dev.extension_set import NAMED
from tools.perf import parse, runs
from tools.task import PREFIX, trusted_mise
lazy from hq.platform.core import seeds
lazy from tools.gate import turn

READY = "/health/ready/"
USER = "operator"


def shown_under(seed: str) -> dict[str, str]:
    """The settings ``seed`` is shown under, from its one declaration."""

    return dict(seeds.get(seed).settings)


# What each target's memory counts. A scratch server's is read from what tools/lib/measured reads
# on the same system: on Linux each process's proportional set size and its swapped share
# (smaps_rollup), so pages the processes share count once; elsewhere its macOS footprint, dirty,
# compressed and swapped memory and no clean page of a file. The two are not one measure, so each
# names itself, and a kept report stands in only under the same. An image's is its cgroup's anon,
# as a release's page shows production's: docker stats adds the page cache charged to the container,
# which is whatever files it read first, not anything the code holds.
LINUX = Path("/proc/self/smaps_rollup").is_file()
SCRATCH_MEMORY = (
    "proportional set size of the serving process, its swapped share included"
    if LINUX
    else "footprint of the serving process"
)
IMAGE_MEMORY = "the container's anonymous memory"
# A first boot migrates and seeds a new database; a later one finds it made.
FIRST_BOOT_S = 900
BOOT_S = 180
# A scratch server's worker stops in under a second; its reloader can hang on past it, holding
# nothing a kill loses, since the database it leaves is SQLite's WAL.
STOP_S = 5
COLD_STARTS = 3
# What the run that started this set for itself, which a server of another
# checkout must not inherit: the gate's database and settings, the task's
# arguments, the environment and the task mise ran.
_OURS = (
    "SEVERINO_DATABASE_PATH",
    "SEVERINO_HQ_PLUGINS",
    "SEVERINO_HQ_REQUIRE_PLUGIN_ADMISSION",
    "DJANGO_DEBUG",
    "DJANGO_SECRET_KEY",
    "DJANGO_ALLOWED_HOSTS",
    "DJANGO_SETTINGS_MODULE",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "IMAGE",
    "MISE_CONFIG_ROOT",
    "MISE_ORIGINAL_CWD",
    "MISE_PROJECT_ROOT",
)


class NotMeasured(Exception):
    """A server would not start, sign in or answer, so nothing it serves was measured."""


def clean_env(**extra: str) -> dict[str, str]:
    """This environment without what the run set for itself, plus ``extra``."""

    # The turn this run holds stays named, so a heavy task it starts (a tree's image:build) goes
    # ahead inside it rather than waiting on it.
    kept = {
        name: value
        for name, value in os.environ.items()
        if name == turn.HELD or (name not in _OURS and not name.startswith((PREFIX, "MISE_TASK_")))
    }
    return kept | extra


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def readiness(url: str) -> int | None:
    """The status ``url`` answers its readiness probe with, or None while nothing answers."""

    try:
        response, _ = http_read.fetch("GET", url + READY, headers={}, timeout=2, limit=0)
    except http_read.UNREACHABLE:
        return None
    return response.status_code


def wait_ready(url: str, deadline_s: float, alive=lambda: True) -> float:
    """Seconds until ``url`` answers ready, polled every 50 ms.

    A 4xx is a refusal no wait changes, so it fails at once; a 503 is a server not ready yet."""

    started = time.monotonic()
    while time.monotonic() - started < deadline_s:
        status = readiness(url)
        if status == 200:
            return time.monotonic() - started
        if status is not None and 400 <= status < 500:
            raise NotMeasured(f"the server at {url} refused the readiness probe with {status}")
        if not alive():
            raise NotMeasured(f"the server at {url} exited before it was ready")
        time.sleep(0.05)
    raise NotMeasured(f"the server at {url} was not ready within {deadline_s:.0f}s")


def run(command: list[str], *, env: dict[str, str] | None = None, cwd: Path | None = None) -> str:
    done = subprocess.run(command, capture_output=True, text=True, env=env, cwd=cwd, check=False)
    if done.returncode:
        said = (done.stderr or done.stdout).strip().splitlines()[-20:]
        raise NotMeasured(f"{' '.join(command[:6])} exited {done.returncode}:\n" + "\n".join(said))
    return done.stdout


def page_queries(output: str) -> dict[str, dict[str, int] | None]:
    """Each page's queries from what `manage.py page_costs` printed, None for one that did not answer 200."""

    lines = output.strip().splitlines()
    walked = json.loads(lines[-1]) if lines else {}
    if "pages" not in walked or walked.get("unread"):
        raise NotMeasured(f"page_costs measured no page: {walked.get('unread') or output.strip()[-400:]!r}")
    return {
        page: {name: cost[name] for name in runs.QUERIES} if cost["status"] == 200 else None
        for page, cost in walked["pages"].items()
    }


# Where a checkout names the extensions its scratch server composes: its
# gitignored mise.local.toml, and the two variables that file sets.
LOCAL = "mise.local.toml"
# Where mise keeps what a run in a worktree records, in the folder worktree() gives it beside the tree.
MISE_STATE = "mise-state"


def scratch_env(tree: Path, *, trusted: bool, alone: bool, named: dict[str, str] | None = None) -> dict[str, str]:
    """What a tree's scratch tasks run under: the extension set ``named`` where one is (a base's, as
    its commit can load it), else this run's; alone, mise reads no mise.local.toml there and the
    extension set it names is not inherited either, so the server composes the host alone."""

    env = clean_env(**(trusted_mise(tree, tree.parent / MISE_STATE) if trusted else {}), **(named or {}))
    # dev:scratch runs with DEBUG on, which compiles every template on every request; perf measures
    # what production serves, so its servers cache templates as production does.
    env["DJANGO_TEMPLATE_CACHE"] = "1"
    if alone:
        env = {name: value for name, value in env.items() if name not in NAMED}
        env["MISE_IGNORED_CONFIG_PATHS"] = str(tree / LOCAL)
    return env


# What a Python traceback ends on: the exception's dotted name and its message, with the indented
# lines a message of several lines goes on in.
_RAISED = re.compile(r"^[A-Za-z_][\w.]*: .+(?:\n[ \t]+\S.*)*", re.MULTILINE)


def unloaded(tree: Path, env: dict[str, str]) -> str | None:
    """The error ``tree``'s HQ stops at as Django loads under ``env``, its system checks
    included, or None when it loads."""

    done = subprocess.run(
        ["mise", "-C", str(tree), "run", "--raw", "manage:scratch", "--", "check"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if not done.returncode:
        return None
    said = f"{done.stdout}\n{done.stderr}"
    # The exception Python ended on, never mise's own line after it saying the task failed.
    if raised := _RAISED.findall(said):
        return " ".join(raised[-1].split())
    return f"manage.py check exited {done.returncode}: {said.strip()[-400:]}"


def set_refused(tree: Path, *, trusted: bool, named: dict[str, str] | None = None) -> str | None:
    """Why ``tree``'s HQ cannot load the extension set where it loads the host alone, as the error
    loading the set stopped at; None where the set loads, or the host alone fails too, a failure
    of the tree's own. The set is one at the tree's plugin API (tools/dev/extension_set.py), so
    what is answered here is a refusal that API does not name: an extension importing what the
    tree lacks."""

    refused = unloaded(tree, scratch_env(tree, trusted=trusted, alone=False, named=named))
    if refused and unloaded(tree, scratch_env(tree, trusted=trusted, alone=True)) is None:
        return refused
    return None


class Scratch:
    """`mise run dev:scratch --seed <seed>` in ``tree``, on a port of its own."""

    measured = SCRATCH_MEMORY

    def __init__(
        self,
        tree: Path,
        log: Path,
        seed: str,
        *,
        trusted: bool = False,
        alone: bool = False,
        named: dict[str, str] | None = None,
    ) -> None:
        self.tree, self.log, self.seed = tree, log, seed
        self.env = scratch_env(tree, trusted=trusted, alone=alone, named=named)
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.server: subprocess.Popen | None = None

    def _mise(self, *args: str) -> list[str]:
        return ["mise", "-C", str(self.tree), "run", *args]

    def _start(self, *flags: str) -> None:
        with self.log.open("a", encoding="utf-8") as sink:
            self.server = subprocess.Popen(
                self._mise("dev:scratch", "--port", str(self.port), *flags),
                env=self.env,
                stdout=sink,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )

    def _alive(self) -> bool:
        return self.server is not None and self.server.poll() is None

    def __enter__(self) -> Scratch:
        self.log.write_text("", encoding="utf-8")
        try:
            self._start("--seed", self.seed)
            wait_ready(self.url, FIRST_BOOT_S, self._alive)
        except BaseException:
            self.stop()
            raise
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def stop(self) -> None:
        """The server's whole process group: mise, uv, the reloader and its worker."""

        if self.server is None:
            return
        stop_group(self.server)
        self.server = None

    def _read(self, task: str, *args: str, env: dict[str, str] | None = None) -> str:
        """What ``task`` prints, run raw so its stdout is the command's own, unlabeled, whatever the
        ref's own task declares."""

        return run(self._mise("--raw", task, *args), env=env or self.env)

    def session(self) -> tuple[str, str]:
        return parse.cookie(self._read("dev:session"))

    def queries(self, pages: list[str]) -> dict[str, dict[str, int] | None]:
        """Each page's queries, counted once the server stops, so its background passes (the keeper, the
        sweeps) write nothing while the walk counts: the last of a side's measurements."""

        self.stop()
        return page_queries(self._read("manage:scratch", "--", "page_costs", *pages))

    def memory(self) -> int:
        """The serving processes' memory, as SCRATCH_MEMORY counts it: under the reloader, its worker alone."""

        listening = run(["lsof", "-nP", f"-iTCP:{self.port}", "-sTCP:LISTEN", "-t"]).split()
        parents = {pid: run(["ps", "-o", "ppid=", "-p", pid]).strip() for pid in listening}
        workers = [pid for pid, parent in parents.items() if parent in parents] or listening
        if not workers:
            raise NotMeasured(f"no process listens on port {self.port}")
        return process_memory(workers)

    def cold_start(self) -> float:
        """Milliseconds from starting again on the database made to ready."""

        self.stop()
        started = time.monotonic()
        self._start("--keep")
        wait_ready(self.url, BOOT_S, self._alive)
        return (time.monotonic() - started) * 1000


def process_memory(pids: list[str]) -> int:
    """What ``pids`` hold together, as SCRATCH_MEMORY counts it."""

    if LINUX:
        return parse.memory_bytes(
            "".join(Path(f"/proc/{pid}/smaps_rollup").read_text(encoding="utf-8") for pid in pids)
        )
    return parse.memory_bytes(run(["footprint", "-f", "bytes", "--noCategories", *(f"-p{pid}" for pid in pids)]))


def stop_group(process: subprocess.Popen) -> None:
    """Terminate ``process`` and everything in its group, killing what outlasts STOP_S."""

    for sent in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, sent)
        deadline = time.monotonic() + STOP_S
        while time.monotonic() < deadline:
            # Reaped, the leader no longer holds its group open.
            process.poll()
            if not _group_alive(process.pid):
                return
            time.sleep(0.1)


def _group_alive(group: int) -> bool:
    # macOS can answer EPERM instead of ESRCH while a stopped server's group is exiting; either
    # way nothing is left there that this process can signal.
    try:
        os.killpg(group, 0)
    except ProcessLookupError, PermissionError:
        return False
    return True


# The image serves on loopback alone (hq/config/serve.py LISTENS_AT), which a published port never
# reaches, so perf hands its server the listener the port reaches, as the host's supervisor would:
# from root, as the server requires, and done once the server closes the connection.
PORT = 8000
HANDOFF_SOCKET = "/run/hq-web/handoff.sock"
_HAND = """
import socket, sys, time
door, port, deadline = sys.argv[1], int(sys.argv[2]), time.monotonic() + float(sys.argv[3])
listener = socket.create_server(("0.0.0.0", port))
while True:
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect(door)
            socket.send_fds(connection, [b"x"], [listener.fileno()])
            connection.recv(1)
        break
    except (FileNotFoundError, ConnectionRefusedError):
        if time.monotonic() > deadline:
            sys.exit(f"nothing took a listener at {door}")
        time.sleep(0.05)
"""


class Image:
    """A built image, run as image:verify:healthy runs it, seeded with a named data set."""

    measured = IMAGE_MEMORY

    def __init__(self, image: str, log: Path, seed: str) -> None:
        self.image, self.log, self.seed = image, log, seed
        self.name = f"severino-hq-perf-{os.getpid()}-{int(time.time())}"
        self.url = ""
        self.started = False
        self.settings: tuple[str, ...] = ()

    def _docker(self, *args: str) -> str:
        return run(["docker", *args])

    def _manage(self, *args: str, env: dict[str, str] | None = None, release: bool = False) -> str:
        """``manage.py <args>`` in the running web, or with ``release`` in a container of its own on
        the volume, as a host's release phase runs."""

        flags = [f"--env={name}={value}" for name, value in (env or {}).items()]
        where = ("run", "--rm", *flags, *self.settings, self.image) if release else ("exec", *flags, self.name)
        return self._docker(*where, "python", "manage.py", *args)

    def _seed(self) -> None:
        """The set, owned by the operator, as dev:scratch --seed makes it, written before the web
        boots: the web's boot writes records of its own, which a seed refuses to merge with."""

        password = {"DJANGO_SUPERUSER_PASSWORD": os.urandom(12).hex()}
        if "seed" in self._manage("help", "--commands", release=True).split():
            # A composed image's extensions write their demos only in a development
            # process (hq.platform.core.seeds), and the image names a database of its
            # own, which SEVERINO_SANDBOX leaves as it is: DEBUG says this one is.
            self._manage("seed", self.seed, "--owner", USER, env={**password, "DJANGO_DEBUG": "1"}, release=True)
            return
        # An image older than the seed registry, measured as the base, holds the showcase alone.
        if self.seed != "showcase":
            raise NotMeasured(f"{self.image} is older than the seed registry, so it seeds no {self.seed}")
        self._manage(
            "createsuperuser",
            "--noinput",
            "--username",
            USER,
            "--email",
            "operator@example.invalid",
            env=password,
            release=True,
        )
        self._manage("seed_demo", release=True)

    def _published(self) -> str:
        address = self._docker("port", self.name, f"{PORT}/tcp").split()[0]
        return f"http://{address}"

    def _serve(self, deadline_s: float) -> None:
        """The started container's server handed its listener, and ready on the published port."""

        self._docker(
            "exec", "--user", "0", self.name, "python", "-c", _HAND, HANDOFF_SOCKET, str(PORT), str(deadline_s)
        )
        self.url = self._published()
        wait_ready(self.url, deadline_s)

    def _gateway(self) -> str:
        """The address a published port's requests arrive from: Docker's bridge gateway."""

        return self._docker("network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}").strip()

    def __enter__(self) -> Image:
        self.settings = (
            "--mount",
            f"type=volume,source={self.name},target=/data",
            "--env",
            "DJANGO_SECRET_KEY=perf-only-container-key-0123456789abcdef0123456789abcdef",
            "--env",
            "DJANGO_ALLOWED_HOSTS=127.0.0.1",
            # A host names what holds HQ's sign-in key; a measured run signs in nowhere.
            "--env",
            "SEVERINO_CLIENT_KEY=file",
            "--env",
            "DJANGO_SESSION_COOKIE_SECURE=0",
            "--env",
            "DJANGO_CSRF_COOKIE_SECURE=0",
            "--env",
            "SEVERINO_LOG_LEVEL=WARNING",
            *(f"--env={name}={value}" for name, value in shown_under(self.seed).items()),
            # HQ refuses any caller outside its trusted networks, and a
            # published port's requests come from the bridge, not loopback.
            "--env",
            f"SEVERINO_TRUSTED_NETWORKS=127.0.0.0/8,{self._gateway()}/32",
        )
        try:
            self.started = True
            # As a host starts it: the release phase migrates in a container
            # of its own, and the web serves only what it migrated. Migrate is
            # the release phase's whole work on a volume that keeps no copy,
            # and an image older than the release phase runs it too. The seed
            # goes in beside it, on the database the web then finds made.
            self._manage("migrate", release=True)
            self._seed()
            self._docker(
                "run",
                "--detach",
                "--name",
                self.name,
                "--publish",
                f"127.0.0.1::{PORT}",
                "--env",
                f"{serve.HANDOFF}={HANDOFF_SOCKET}",
                *self.settings,
                self.image,
            )
            self._serve(FIRST_BOOT_S)
        except BaseException:
            self.stop()
            raise
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def stop(self) -> None:
        if self.started:
            self.log.write_text(
                subprocess.run(["docker", "logs", self.name], capture_output=True, text=True, check=False).stdout,
                encoding="utf-8",
            )
            subprocess.run(["docker", "rm", "--force", self.name], capture_output=True, check=False)
            subprocess.run(["docker", "volume", "rm", "--force", self.name], capture_output=True, check=False)
            self.started = False

    def session(self) -> tuple[str, str]:
        # dev_session refuses without DEBUG; the session it writes is the
        # serving process's, which shares the database and the key.
        return parse.cookie(self._manage("dev_session", USER, env={"DJANGO_DEBUG": "1"}))

    def queries(self, pages: list[str]) -> dict[str, dict[str, int] | None]:
        return page_queries(self._manage("page_costs", *pages))

    def memory(self) -> int:
        return parse.container_anon_bytes(self._docker("exec", self.name, "cat", "/sys/fs/cgroup/memory.stat"))

    def cold_start(self) -> float:
        """Milliseconds from starting the stopped container again to ready."""

        self._docker("stop", self.name)
        started = time.monotonic()
        self._docker("start", self.name)
        self._serve(BOOT_S)
        return (time.monotonic() - started) * 1000
