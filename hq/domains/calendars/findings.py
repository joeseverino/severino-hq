"""What the calendar holds that waits on a person: entries that link to nothing."""

from hq.platform.application.findings.model import FindingRule
from hq.platform.application.references import links_to_nothing

from .models import Entry

RULES: tuple[FindingRule, ...] = (links_to_nothing("event-links-to-nothing", Entry),)
