"""The calendar contract: what a domain puts on HQ's calendar.

A domain returns ``CalendarSource`` values from ``PluginIntegration.calendars``.
Each source answers what falls between two days, from what the domain already
holds; the calendar composes every domain's sources and stores none of them.
A source declared ``shown=False`` starts unchecked until the operator checks it.

A referable kind's ``in_feeds`` reads a ``SubscribedEvent`` and names the row
it is about; ``events_about`` reads the events of many rows back in one query,
and ``plant_calendar`` writes a subscribed calendar for a demo
(docs/Plugins.md, Subscribed calendars).
"""

from hq.domains.calendars.feeds import events_about, plant_calendar
from hq.platform.application.calendar import CalendarEvent, CalendarSource, SubscribedEvent

__all__ = ["CalendarEvent", "CalendarSource", "SubscribedEvent", "events_about", "plant_calendar"]
