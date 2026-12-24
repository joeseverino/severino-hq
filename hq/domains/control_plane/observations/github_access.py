"""Who and what can reach a repository, how its Actions may run and which of
GitHub's security features it has, as ``github.repository`` holds them, with
the words every page says each in."""

from typing import Annotated, Literal

from hq.platform.application.display_words import Code
from hq.platform.application.labels import capfirst
from hq.platform.application.reasons import Checked

from .contract import ObservationRecord, Stamp


def in_words(said: str) -> str:
    """A word GitHub adds, whose own words HQ has none for, as its name reads."""

    return capfirst(said.replace("_", " "))


class Collaborator(ObservationRecord):
    login: str
    role: str = ""


class DeployKey(ObservationRecord):
    # Its owner's name for it ("example-pull on example-host"), said as written.
    title: Annotated[str, Checked(Code)] = ""
    read_only: bool = False
    last_used: Stamp = None
    created_at: Stamp = None


# A feature's status, as GitHub's security_and_analysis answers it; None where
# GitHub answered no status.
FeatureStatus = Literal["enabled", "disabled"] | None


class Security(ObservationRecord):
    """Each feature of GitHub's ``security_and_analysis`` HQ reads, by
    GitHub's own name; one the plan does not offer is absent.

    Declared here so the bridge's door takes the names as the contract's own,
    though several hold the word "secret": each holds only a status.
    """

    advanced_security: FeatureStatus = None
    code_security: FeatureStatus = None
    dependabot_security_updates: FeatureStatus = None
    secret_scanning: FeatureStatus = None
    secret_scanning_push_protection: FeatureStatus = None
    secret_scanning_non_provider_patterns: FeatureStatus = None
    secret_scanning_validity_checks: FeatureStatus = None
    secret_scanning_ai_detection: FeatureStatus = None
    secret_scanning_delegated_alert_dismissal: FeatureStatus = None
    secret_scanning_delegated_bypass: FeatureStatus = None


# Each feature as GitHub's settings name it.
FEATURES = {
    "advanced_security": "Advanced Security",
    "code_security": "Code Security",
    "dependabot_security_updates": "Dependabot security updates",
    "secret_scanning": "Secret scanning",
    "secret_scanning_push_protection": "Push protection",
    "secret_scanning_non_provider_patterns": "Non-provider patterns",
    "secret_scanning_validity_checks": "Validity checks",
    "secret_scanning_ai_detection": "AI secret detection",
    "secret_scanning_delegated_alert_dismissal": "Delegated alert dismissal",
    "secret_scanning_delegated_bypass": "Delegated bypass",
}
# Whose actions its workflows may use, by GitHub's ``allowed-actions``, "" where its Actions are off.
_ACTIONS_ALLOWED = {
    "": "",
    "all": "Any action allowed",
    "local_only": "Only its owner's actions allowed",
    "selected": "Only chosen actions allowed",
}


class RepositoryAccess(ObservationRecord):
    """Who and what can reach a repository, and how its Actions may run."""

    visibility: str = ""
    collaborators: tuple[Collaborator, ...] = ()
    deploy_keys: tuple[DeployKey, ...] = ()
    allowed_actions: str = ""
    pinning_required: bool = False
    # The workflow token's default permission, GitHub's word for it: a name
    # the door would strike, holding only one of two words.
    token: Literal["read", "write"]
    token_approves_reviews: bool = False
    vulnerability_alerts: bool = False
    # None where the plan offers none of the features, which is not "off".
    security: Security | None = None

    @property
    def actions_said(self) -> str:
        """Whose actions its workflows may use."""

        return _ACTIONS_ALLOWED.get(self.allowed_actions, in_words(self.allowed_actions))
