"""What the estate's preview on the server wrote of what it would change,
as Ansible prints a check run with ``--diff``: longer than a statement ever
held, over two machines and several plays, one of them with no task, one
whose tasks only include others and one its machines went through at their
own pace, with names wider than a phone and a task that failed."""

from .names import EDGE, MACHINE

# The units it would rewrite, each a task whose diff changes a few lines.
_UNITS = tuple(f"example-unit-{number:02d}" for number in range(21))
# The files one task installs, each its own diff and its own line of what changed.
_HARDENED = (
    "/etc/sysctl.d/60-example-hardening-with-a-longer-name.conf",
    "/etc/ssh/sshd_config.d/10-example.conf",
    "/etc/apt/apt.conf.d/52-example-unattended-upgrades",
)
_JOURNAL = "/etc/systemd/journald.conf.d"


def _changed(machine: str, item: str = "") -> str:
    return f"changed: [{machine}] => (item={item})\n" if item else f"changed: [{machine}]\n"


def _diff(path: str, before: str, after: str) -> str:
    return f"--- before: {path}\n+++ after: {path}\n@@ -1 +1 @@\n-{before}\n+{after}\n"


def _included(task: str, path: str) -> str:
    return f"TASK [{task}] ***\nincluded: /srv/example/roles/{path} for {MACHINE}, {EDGE}\n\n"


def _agent(machine: str) -> str:
    """A role as one machine of a free play reaches it."""

    unit = _diff("/etc/systemd/system/example-agent.service", "# Example before", "# Example after")
    return (
        f"TASK [example_agent : Install the agent's unit] ***\n{unit}{_changed(machine)}\n"
        f"TASK [example_agent : Start the agent] ***\n{_changed(machine)}\n"
    )


def _unit(unit: str, number: int) -> str:
    path = f"/etc/systemd/system/{unit}.service"
    unchanged = "".join(f" Environment=EXAMPLE_SETTING_{n}=value-{n}\n" for n in range(8))
    return (
        f"TASK [Install {unit}'s unit] ***\n"
        f"--- before: {path}\n"
        f"+++ after: {path}\n"
        f"@@ -1,14 +1,15 @@\n"
        " [Unit]\n"
        f" Description=Example service {number}\n"
        " After=network-online.target\n"
        " \n"
        " [Service]\n"
        f"-ExecStart=/usr/bin/{unit} --listen 80{number:02d}\n"
        f"+ExecStart=/usr/bin/{unit} --listen 80{number:02d} --cache /srv/example-data-with-a-longer-name/{unit}\n"
        "+MemoryMax=256M\n"
        f"{unchanged}"
        f"{_changed(MACHINE)}"
        "\n"
        f"TASK [Restart {unit}] ***\n"
        f"{_changed(MACHINE)}"
        "\n"
    )


def _rules(count: int) -> str:
    return "".join(f"+    ip saddr 192.0.2.{n} tcp dport 8443 accept\n" for n in range(1, count + 1))


# As Ansible's file module writes it: no path beside its headers, which its lines hold.
_FOLDERS = (
    "--- before\n"
    "+++ after\n"
    "@@ -1,4 +1,4 @@\n"
    " {\n"
    f'     "path": "{_JOURNAL}",\n'
    '-    "state": "absent"\n'
    '+    "state": "directory"\n'
    " }\n"
    "\n"
)

# What the firewall's preview wrote on the edge machine, which names none of its changes.
FIREWALL_PREVIEW = (
    "PLAY [Each host's firewall] ***\n"
    "\n"
    "TASK [host_firewall : Write the rules] ***\n"
    f"{_diff('/etc/nftables.conf', 'tcp dport 8088 accept', 'tcp dport 9100 accept')}{_changed(EDGE)}"
    "\n"
    "RUNNING HANDLER [host_firewall : Load the rules] ***\n"
    f"{_changed(EDGE)}"
    "\n"
    "PLAY RECAP ***\n"
    f"{EDGE} : ok=12 changed=2 unreachable=0 failed=0 skipped=0 rescued=0 ignored=0\n"
)
PREVIEW = (
    "example-admit: admitted a8e5f85dc2d2, 6 signed commits past f6d092a030f3\n"
    "/usr/lib/python3/dist-packages/example/ciphers.py:12: ExampleDeprecationWarning: ExampleCipher has moved"
    " and will be removed from this module in 48.0.0.\n"
    '  "class": algorithms.ExampleCipher,\n'
    "\n"
    "PLAY [Each host's facts] ***\n"
    "\n"
    "PLAY [Each host's firewall] ***\n"
    "\n"
    + _included("host_firewall : Read what this host holds", "host_firewall/tasks/held.yml")
    + _included("host_firewall : Read what this host holds now", "host_firewall/tasks/held.yml")
    + "PLAY [Every host's base] ***\n"
    "\n"
    "TASK [host_hardening : Make the folders] ***\n"
    f"{_FOLDERS}{_changed(EDGE, _JOURNAL)}{_FOLDERS}{_changed(MACHINE, _JOURNAL)}"
    "\n"
    "TASK [host_hardening : Install the files each machine keeps its hardening settings in] ***\n"
    + "".join(_diff(path, "# Example before", "# Example after") + _changed(MACHINE, path) for path in _HARDENED)
    + "\n"
    "TASK [host_updates : Hold back the example packages upgraded by hand] ***\n"
    f"{_changed(EDGE)}{_changed(MACHINE)}"
    "\n"
    + _included("host_hardening : Load the audit rules", "host_hardening/tasks/audit.yml")
    + "RUNNING HANDLER [host_hardening : Load the kernel settings] ***\n"
    f"{_changed(MACHINE)}"
    "\n"
    "PLAY [Each host's agent] ***\n"
    "\n" + _agent(EDGE) + _agent(MACHINE) + "PLAY [The server's units] ***\n"
    "\n" + "".join(_unit(unit, number) for number, unit in enumerate(_UNITS)) + "PLAY [The server's firewall] ***\n"
    "\n"
    "TASK [Merge the guard into the ruleset] ***\n"
    "--- before: /etc/nftables.conf\n"
    "+++ after: /etc/nftables.conf\n"
    "@@ -40,3 +40,123 @@\n"
    "   chain input {\n" + _rules(120) + "   }\n"
    f"{_changed(MACHINE)}"
    "\n"
    "TASK [render_secrets : Send the tree] ***\n"
    f"{_changed(MACHINE)}"
    "\n"
    "TASK [render_secrets : Send the tree] ***\n"
    f"{_changed(MACHINE)}"
    "\n"
    "TASK [Check the guard covers the live subnet] ***\n"
    f'fatal: [{MACHINE}]: FAILED! => {{"msg": "The guard does not cover 198.51.100.0/24"}}\n'
    "...ignoring\n"
    "\n"
    "PLAY RECAP ***\n"
    f"{EDGE} : ok=21 changed=2 unreachable=0 failed=0 skipped=4 rescued=0 ignored=0\n"
    f"{MACHINE} : ok=62 changed=49 unreachable=0 failed=0 skipped=4 rescued=0 ignored=1\n"
    "\n"
    "TASKS RECAP ***\n"
    "===============================================================================\n"
    "render_secrets : Send the tree ----------------------------------------- 12.34s\n"
    "Install example-unit-00's unit ------------------------------------------ 3.21s\n"
)
