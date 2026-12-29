"""The keys of a Compose service HQ's hardening changes write, each as the one
text it may be written in, and the keys they remove.

The declaration of a proposal is held to them, and so, through the bridge
contract, is the controller that commits it, whatever a web process asks. A
value HQ never proposes (a root user, ``privileged: true``, a YAML tag) has no
text here, and a mount is only ever made read-only, named by its target. What a
value alone cannot show (that a capability or an image is the service's own)
the controller reads from the file it edits (``controller/providers/compose_powers.go``).
"""

from typing import Literal, get_args

type ComposeKey = Literal[
    "cap_drop", "healthcheck", "image", "mem_limit", "ports", "privileged", "security_opt", "user"
]
type RemovedKey = Literal["devices", "network_mode", "pid"]
# The tag suffix of an image's flavor HQ moves a service to, of the release it runs.
type Flavor = Literal["-alpine", "-rootless"]

# Text inside quotes: no quote, escape, line or variable of Compose's.
_TEXT = r'[^"\\$\r\n]+'
_PORT = r"[0-9]{1,5}"
_HEALTHCHECK = (
    rf'healthcheck:\n  test: \["CMD-SHELL", "wget -q --spider http://127\.0\.0\.1:{_PORT}/[A-Za-z0-9/_-]* '
    r'\|\| exit 1"\]\n  interval: 30s\n  timeout: 5s\n  retries: 3'
)

_WRITTEN = (
    r'cap_drop:\n  - "ALL"',
    r'cap_add:(?: \[\]|(?:\n  - "[A-Z_]+")+)',
    _HEALTHCHECK,
    r'image: "[A-Za-z0-9][A-Za-z0-9._:/-]*(?:' + "|".join(get_args(Flavor.__value__)) + r')"',
    r"mem_limit: [1-9][0-9]*m",
    rf'ports:(?:\n  - "[0-9]{{1,3}}(?:\.[0-9]{{1,3}}){{3}}:{_PORT}:{_PORT}(?:/udp|/sctp)?")+',
    r"privileged: false",
    rf'security_opt:(?:\n  - "{_TEXT}")+',
    r'user: "[1-9][0-9]*:[1-9][0-9]*"',
)
# What a proposal sets, whole: any of them, a line apart.
WRITTEN = rf"^(?:(?:{'|'.join(_WRITTEN)})(?:\n|$))*$"
