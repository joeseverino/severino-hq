"""Development-only layers. Off unless asked for, and never on an install.

The environment routes the scratch sign-in link only on the scratch profile on
loopback, so it cannot reach production. The image's trial routes the link in
code (hq/config/trial.py).
"""

from hq.config.networks import is_loopback

# What the API reference's policy drops, since its bundle assigns markup to
# `innerHTML`, which Trusted Types refuses.
TRUSTED_TYPES_DIRECTIVES = frozenset({"require-trusted-types-for", "trusted-types"})


def without_trusted_types(policy: dict[str, list[str]]) -> dict[str, list[str]]:
    """The policy minus the Trusted Types directives."""

    return {key: value for key, value in policy.items() if key not in TRUSTED_TYPES_DIRECTIVES}


def scratch_account(*, debug: bool, profile: str, host: str, account: str, testing: bool) -> str:
    """The account the scratch server's sign-in link signs in, or "" where no link is routed."""

    if not debug or profile != "scratch" or testing or not is_loopback(host):
        return ""
    return account
