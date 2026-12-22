"""What a held request is about, and how a handler declares the baseline a
person compares it to and the words its card reads.

The declarations alone, apart from ``approvals``, which measures a request and
decides it, so a handler, a policy and a card read them without loading the
gate.
"""

from dataclasses import dataclass
from typing import Any

from django.utils.crypto import salted_hmac

from hq.platform.core.digests import canonical

DECLARATIONS = "infrastructure"


@dataclass(frozen=True, slots=True)
class ApprovalSubject:
    """What a held request is about, and what it would be measured against."""

    kind: str
    resource_key: str
    baseline: dict[str, Any]


def fingerprint(capability: str, target: Any, payload: dict[str, Any], baseline: dict[str, Any]) -> str:
    """One digest over the requested call and the state it was read against.

    Both halves matter and for different reasons. The call is what would run, so
    a second request differing by one character is a different decision. The
    baseline is what a person compared it to, so a declaration that moves while
    the request waits makes the comparison they were shown untrue, and an
    approval of an untrue comparison is not an approval of anything.

    Keyed, since the caller is answered with it: the baseline may hold what
    the caller may not read, which a plain digest would let it guess and check.
    """

    covered = canonical(
        {
            "capability": capability,
            "target": "" if target is None else str(target),
            "payload": payload,
            "baseline": baseline,
        }
    )
    return salted_hmac("approval-request", covered, algorithm="sha256").hexdigest()


# The key of a measured baseline that holds the comparison a person decides
# on, as ``{"before": ..., "after": ...}``, with the ``kind`` whose schema words
# them where they are a kind's settings (``approval_review.preview``).
COMPARED = "compared"
# The key of a measured baseline that holds what the change reaches that a
# person should weigh before approving it, each a sentence the card warns with
# (``approval_review.review``).
WARNINGS = "warnings"


def every_call(_command: Any) -> bool:
    """``CapabilitySpec.waits`` for a command whose every call from an agent waits."""

    return True


def no_rule_allows(spec) -> bool:
    """Whether every call of ``spec`` an agent asks waits for a person, so no agent rule may allow it."""

    return spec.waits is every_call
