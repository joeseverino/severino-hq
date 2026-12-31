"""The worker's two uses of ansible-runner: a bound run's playbook, and a role's
argument spec as ``ansible-doc`` reads it. Every argument is fixed here or
comes from the bound run (``claim.bind``), so no claim or project adds an
option, a configuration file or a login. How a run is confined:
docs/Playbooks.md, "The worker and its logins".
"""

import json
import os
import shlex
import sys
import tempfile
from collections.abc import Callable, Collection, Mapping
from functools import cache
from pathlib import Path
from typing import Any

lazy import ansible_runner
lazy import yaml

from .claim import Refused, Run
from .connections import Target
from .preview import PREVIEW_DIR, handed
from .worker import Ran, Runner

# Each path Ansible searches for plugins and modules beyond the ones it ships
# and the image installs, by the variable that sets it: its configuration's
# ``*_PLUGIN_PATH``, ``DEFAULT_MODULE_PATH`` and ``DEFAULT_MODULE_UTILS_PATH``
# (ansible-core 2.22's ``config/base.yml``; the smoke holds this to them).
PLUGIN_PATHS = (
    "ANSIBLE_ACTION_PLUGINS",
    "ANSIBLE_BECOME_PLUGINS",
    "ANSIBLE_CACHE_PLUGINS",
    "ANSIBLE_CALLBACK_PLUGINS",
    "ANSIBLE_CLICONF_PLUGINS",
    "ANSIBLE_CONNECTION_PLUGINS",
    "ANSIBLE_DOC_FRAGMENT_PLUGINS",
    "ANSIBLE_FILTER_PLUGINS",
    "ANSIBLE_HTTPAPI_PLUGINS",
    "ANSIBLE_INVENTORY_PLUGINS",
    "ANSIBLE_LIBRARY",
    "ANSIBLE_LOOKUP_PLUGINS",
    "ANSIBLE_MODULE_UTILS",
    "ANSIBLE_NETCONF_PLUGINS",
    "ANSIBLE_STRATEGY_PLUGINS",
    "ANSIBLE_TERMINAL_PLUGINS",
    "ANSIBLE_TEST_PLUGINS",
    "ANSIBLE_VARS_PLUGINS",
)
# Where the collections ``collections.yml`` pins are installed: in the Python
# environment the runner group is, so the image's copy of that environment
# carries them and the smoke's own environment holds its own.
COLLECTIONS = Path(sys.prefix, "share", "ansible", "collections")
# Where a project's roles are, by Ansible's directory layout: ``roles/`` at its
# root, beside ``playbooks/``.
ROLES = "roles"
# The variable that says whether a task escalates, above each keyword.
BECOME = "ansible_become"
# The files a run's extra vars are handed over in, inside its private
# directory: its data, and the worker's pins (``write_extravars``).
DATA = "data.yml"
EXTRAVARS = "extravars.yml"
# Ansible's tag for text it must never read as a template.
UNSAFE = "!unsafe"
# Each host's login (``login``), by the host's name, as one extra var.
LOGINS = "hq_logins"
# The host var naming which of ``LOGINS`` a host is reached through: its own
# name, in the inventory. A task delegated to another host reads that host's
# vars for its connection (``executor/task_executor.py``, ``cvars``), so it
# goes through the delegated host's login.
LOGIN = "hq_login"
# Every variable the ssh connection plugin reads for where it connects, as
# whom, with which key or password, and with which program and arguments
# (``plugins/connection/ssh.py`` in ansible-core 2.22; the smoke holds this to
# it): each the field of the login ``LOGIN`` names it is pinned to, or None
# for one no run sets. Each is an extra var, the one place Ansible ranks above
# a play's, a role's, a task's, ``set_fact`` and ``include_vars``
# (``vars/manager.py``, ``get_vars``), so every value comes from a login the
# run carries, whole. A playbook that sets ``LOGIN`` only picks another of
# them, as ``delegate_to`` does, and one naming a login the run does not carry
# fails its task. A var of the plugin's outranks its keyword
# (``remote_user``), and None hides a play's value, leaving the setting at its
# default (``config/manager.py``, ``get_config_value_and_origin``).
PINNED: Mapping[str, str | None] = {
    "ansible_host": "host",
    "ansible_ssh_host": "host",
    "ansible_port": "port",
    "ansible_ssh_port": "port",
    "ansible_user": "user",
    "ansible_ssh_user": "user",
    "ansible_private_key_file": "key",
    "ansible_ssh_private_key_file": "key",
    "ansible_ssh_common_args": "args",
    "ansible_host_key_checking": "checks_host_key",
    "ansible_ssh_host_key_checking": "checks_host_key",
    "ansible_private_key": None,
    "ansible_ssh_private_key": None,
    "ansible_private_key_passphrase": None,
    "ansible_ssh_private_key_passphrase": None,
    "ansible_password": None,
    "ansible_ssh_pass": None,
    "ansible_ssh_password": None,
    "ansible_ssh_pkcs11_provider": None,
    "ansible_ssh_args": None,
    "ansible_ssh_extra_args": None,
    "ansible_scp_extra_args": None,
    "ansible_sftp_extra_args": None,
    "ansible_ssh_executable": None,
    "ansible_scp_executable": None,
    "ansible_sftp_executable": None,
    "ansible_control_path": None,
    "ansible_control_path_dir": None,
}
# Every variable the worker sets itself, which no parameter of the same name
# reaches Ansible beside.
OWN = frozenset({*PINNED, LOGINS, LOGIN, BECOME})
# How long ansible-doc may take to read a project's argument specs.
DOC_TIMEOUT_SECONDS = 60


def login(target: Target) -> dict[str, Any]:
    """How ``target`` is reached, as ``LOGINS`` holds it: every value ``PINNED`` reads."""

    options = target.ssh_options
    return {
        "host": target.host,
        "port": target.port,
        "user": target.user,
        "key": str(target.identity),
        "args": shlex.join(part for option in options for part in ("-o", option)),
        "checks_host_key": True,
    }


def _inventory(logins: Mapping[str, Target]) -> dict[str, Any]:
    """Each host the run reaches, opened over ssh as a shell of its type
    through its own login; where to and as whom is ``PINNED``'s."""

    return {
        "all": {
            "hosts": {
                host: {
                    "ansible_connection": "ssh",
                    LOGIN: host,
                    **({"ansible_shell_type": each.shell_type} if each.shell_type else {}),
                }
                for host, each in logins.items()
            }
        }
    }


def environment(private_data_dir: Path, project_dir: Path) -> dict[str, str]:
    """What every Ansible program the worker starts is told: its configuration
    and every path it searches, all inside ``private_data_dir`` but the
    project's roles and the shipped collections.

    Writes the empty configuration file it names, since Ansible falls back to
    the working directory's ``ansible.cfg`` when that file does not exist.
    """

    config = private_data_dir / "ansible.cfg"
    config.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    config.write_text("# The worker's own: a project's ansible.cfg is never read.\n", encoding="utf-8")
    # A directory nothing creates: ansible-runner adds its own callback's
    # directory after the callback path, and nothing else is found.
    nothing = str(private_data_dir / "plugins")
    return {
        "ANSIBLE_CONFIG": str(config),
        "ANSIBLE_HOME": str(private_data_dir / "home"),
        "ANSIBLE_LOCAL_TEMP": str(private_data_dir / "tmp"),
        "ANSIBLE_SSH_CONTROL_PATH_DIR": str(private_data_dir / "cp"),
        "ANSIBLE_HOST_KEY_CHECKING": "True",
        # Discovery without its warning, which would stand beside the first
        # task on every machine of every run.
        "ANSIBLE_PYTHON_INTERPRETER": "auto_silent",
        "ANSIBLE_ROLES_PATH": str(project_dir / ROLES),
        "ANSIBLE_COLLECTIONS_PATH": str(COLLECTIONS),
        "ANSIBLE_COLLECTIONS_SCAN_SYS_PATH": "False",
        **dict.fromkeys(PLUGIN_PATHS, nothing),
    }


def extravars(run: Run) -> dict[str, Any]:
    """The run's data: its parameters but any of ``OWN``'s names, each host's
    login, and for a run through the read login, escalation turned off.

    Off as an extra var, the one place Ansible ranks above every ``become`` a
    project can set.
    """

    found = {name: value for name, value in run.parameters.items() if name not in OWN}
    found[LOGINS] = {host: login(target) for host, target in run.logins.items()}
    if not run.escalates:
        found[BECOME] = False
    return found


def as_data(value: Mapping[str, Any]) -> str:
    """``value`` as one YAML mapping tagged ``!unsafe`` once, at its root.

    Ansible reads an extra var's text as a template, lookups included, which
    run on the worker, and never templates what ``!unsafe`` tags, at any
    depth below it. ansible-core resolves the tagged node itself as if it were
    plain, ignoring its quotes (``construct_yaml_unsafe``), so the tag sits on
    the mapping, whose own type is never in doubt, and every value below it
    keeps the type YAML's quoting gives it: ``"14:00"`` stays text.
    """

    return f"{UNSAFE} " + yaml.safe_dump(dict(value), default_flow_style=True, allow_unicode=True, width=sys.maxsize)


def _write(path: Path, text: str) -> Path:
    """``text`` as a new file at ``path`` only the worker's account reads."""

    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


def write_extravars(run: Run, private_data_dir: Path) -> tuple[Path, Path]:
    """The run's extra vars as the two files ``arguments`` names: its data
    (``as_data``), and ``PINNED``, each the worker's own template of the field
    of the login the connecting host names, or null."""

    pinned = {name: None if field is None else f"{{{{ {LOGINS}[{LOGIN}].{field} }}}}" for name, field in PINNED.items()}
    return (
        _write(private_data_dir / DATA, as_data(extravars(run))),
        _write(private_data_dir / EXTRAVARS, json.dumps(pinned) + "\n"),
    )


def arguments(run: Run, private_data_dir: Path) -> dict[str, Any]:
    """What ansible-runner is called with for ``run``, callbacks aside."""

    return {
        "private_data_dir": str(private_data_dir),
        "artifact_dir": str(private_data_dir / "artifacts"),
        "ident": run.operation,
        "project_dir": str(run.procedure.project_dir),
        "playbook": run.procedure.playbook,
        "inventory": _inventory(run.logins),
        # The play runs on the run's hosts alone; the rest of the inventory
        # is only where a task may be delegated.
        "limit": ",".join(run.hosts),
        # Files (``write_extravars``), never a mapping: ansible-runner puts a
        # mapping on the command line as JSON, where nothing can be tagged.
        # The data goes in ``cmdline``, the pins in ``extravars``, which
        # ansible-runner 2.4 puts after it; the data holds none of the pins'
        # names, so neither order lets a parameter stand in for one.
        # A preview is Ansible's check mode, where only a task that declares
        # ``check_mode: false`` acts.
        "cmdline": shlex.join(["-e", f"@{private_data_dir / DATA}", *(["--check"] if run.check else [])]),
        "extravars": str(private_data_dir / EXTRAVARS),
        # Where the playbook writes what it changes on each machine (``preview``).
        "envvars": {
            **environment(private_data_dir, run.procedure.project_dir),
            PREVIEW_DIR: str(_preview(private_data_dir)),
        },
        # ansible-runner's own job timeout: past it, the run is killed and
        # ends as ``timeout``.
        "timeout": run.timeout_seconds,
        "suppress_env_files": True,
        "suppress_output_file": True,
        "suppress_ansible_output": True,
        "quiet": True,
    }


def _preview(private_data_dir: Path) -> Path:
    return private_data_dir / "preview"


def runner(scratch: Path) -> Runner:
    """A runner whose private data lives under ``scratch``."""

    def run_playbook(
        run: Run, *, on_event: Callable[[Mapping[str, Any]], None], should_stop: Callable[[], bool]
    ) -> Ran:
        with tempfile.TemporaryDirectory(prefix="run-", dir=scratch) as private:
            _preview(Path(private)).mkdir(mode=0o700)

            def event_handler(event: Mapping[str, Any]) -> bool:
                on_event(event)
                # False keeps the event out of the artifact directory: the
                # report is the only record of a run that leaves the worker.
                return False

            write_extravars(run, Path(private))
            thread, started = ansible_runner.run_async(
                **arguments(run, Path(private)),
                event_handler=event_handler,
                # Asked every few seconds while the playbook runs; True kills it.
                cancel_callback=should_stop,
            )
            thread.join()
            return Ran(str(started.status), handed(_preview(Path(private))))

    return run_playbook


# The argument spec of role ``role`` at its ``main`` entry point, as a playbook
# in ``playbook_dir`` of the project at ``project_dir`` finds it; None when
# the role declares none. It may refuse.
RoleSpec = Callable[[str, Path, Path], Mapping[str, Any] | None]


def role_spec(scratch: Path) -> RoleSpec:
    """A reader of role argument specs, every role of a project in one
    ansible-doc, which takes about as long as for one, in a directory of its
    own under ``scratch``."""

    @cache
    def every(playbook_dir: Path, project_dir: Path) -> Mapping[str, Any]:
        homes = {base / ROLES for base in (playbook_dir, project_dir)}
        roles = sorted({role.name for home in homes if home.is_dir() for role in home.iterdir() if role.is_dir()})
        if not roles:
            return {}
        with tempfile.TemporaryDirectory(prefix="doc-", dir=scratch) as private:
            response, _said = ansible_runner.get_plugin_docs(
                # One role it cannot read leaves out that role alone.
                ["--no-fail-on-errors", "--", *roles],
                plugin_type="role",
                response_format="json",
                playbook_dir=str(playbook_dir),
                private_data_dir=private,
                # ansible-doc runs here, so no project file is its working directory's.
                host_cwd=private,
                envvars=environment(Path(private), project_dir),
                suppress_env_files=True,
                quiet=True,
                timeout=DOC_TIMEOUT_SECONDS,
            )
        return response if isinstance(response, Mapping) else {}

    def read(role: str, playbook_dir: Path, project_dir: Path) -> Mapping[str, Any] | None:
        response = every(playbook_dir, project_dir)
        if role in response:
            return entry_point(role, response)
        # ansible-doc leaves out a role it cannot find, one with
        # no spec and one whose spec it cannot read, told apart only in warnings
        # that name the worker's own paths, so the role's own files say which.
        home = next((at for base in (playbook_dir, project_dir) if (at := base / ROLES / role).is_dir()), None)
        if home is None:
            raise Refused("NoArgumentSpec", f"Role {role} is missing. Add it at roles/{role}/ in the repository.")
        if any(home.glob("meta/argument_specs.*")):
            raise Refused("NoArgumentSpec", f"Ansible can't read the argument spec of role {role}.")
        return None

    return read


# Every module the worker's Ansible finds, each by its full name. It may refuse.
Modules = Callable[[], Collection[str]]


def modules(scratch: Path) -> Modules:
    """A reader of the modules ansible-doc lists (``ansible-doc -l -j -t
    module``) with the pinned configuration: ansible.builtin's and each
    shipped collection's, read in a directory of its own under ``scratch``."""

    def read() -> frozenset[str]:
        with tempfile.TemporaryDirectory(prefix="doc-", dir=scratch) as private:
            response, _said = ansible_runner.get_plugin_list(
                response_format="json",
                plugin_type="module",
                private_data_dir=private,
                host_cwd=private,
                envvars=environment(Path(private), Path(private)),
                suppress_env_files=True,
                quiet=True,
                timeout=DOC_TIMEOUT_SECONDS,
            )
        if not isinstance(response, Mapping) or not response:
            raise Refused("ModulesUnread", "Ansible didn't list the worker's modules.")
        return frozenset(name for name in response if isinstance(name, str))

    return read


def entry_point(role: str, response: Any) -> Mapping[str, Any] | None:
    """The ``main`` entry point of ``role`` in what ``ansible-doc -t role -j``
    answered, or None when the role declares no argument spec there."""

    found = response.get(role) if isinstance(response, Mapping) else None
    if not isinstance(found, Mapping):
        raise Refused("NoArgumentSpec", f"Ansible described another role in place of {role}.")
    points = found.get("entry_points")
    main = points.get("main") if isinstance(points, Mapping) else None
    if not isinstance(main, Mapping):
        return None
    # Its options and words alone: ansible-doc adds where the role is on this
    # machine, which is the worker's and no part of the spec.
    kept = {name: main[name] for name in ("short_description", "description", "options") if name in main}
    spec: dict[str, Any] = json.loads(json.dumps(kept))
    return spec
