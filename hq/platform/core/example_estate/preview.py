"""What the estate's preview on the server wrote of what it would change,
as Ansible prints a check run with ``--diff``: longer than a statement ever
held, so its run's page draws every task of it folded."""

from .names import MACHINE

# The units it would rewrite, each a task whose diff changes a few lines.
_UNITS = tuple(f"example-unit-{number:02d}" for number in range(21))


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
        f"changed: [{MACHINE}]\n"
        "\n"
        f"TASK [Restart {unit}] ***\n"
        f"changed: [{MACHINE}]\n"
        "\n"
    )


def _rules(count: int) -> str:
    return "".join(f"+    ip saddr 192.0.2.{n} tcp dport 8443 accept\n" for n in range(1, count + 1))


PREVIEW = (
    f"Admitted example-revision for {MACHINE}\n"
    "\n"
    "PLAY [The server's units] ***\n"
    "\n" + "".join(_unit(unit, number) for number, unit in enumerate(_UNITS)) + "PLAY [The server's firewall] ***\n"
    "\n"
    "TASK [Merge the guard into the ruleset] ***\n"
    "--- before: /etc/nftables.conf\n"
    "+++ after: /etc/nftables.conf\n"
    "@@ -40,3 +40,123 @@\n"
    "   chain input {\n" + _rules(120) + "   }\n"
    f"changed: [{MACHINE}]\n"
    "\n"
    "TASK [render_secrets : Send the tree] ***\n"
    f"changed: [{MACHINE}]\n"
    "\n"
    "TASK [render_secrets : Send the tree] ***\n"
    f"changed: [{MACHINE}]\n"
    "\n"
    "TASK [Check the guard covers the live subnet] ***\n"
    f'fatal: [{MACHINE}]: FAILED! => {{"msg": "The guard does not cover 198.51.100.0/24"}}\n'
    "...ignoring\n"
    "\n"
    "PLAY RECAP ***\n"
    f"{MACHINE} : ok=58 changed=43 unreachable=0 failed=0 skipped=4 rescued=0 ignored=1\n"
)
