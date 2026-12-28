"""Move what is stored under the ids of the records and of the infrastructure to their new names.

``infrastructure`` is the old name of one and the new name of the other, so
the records move first, and last on the way back.
"""

import re

from django.db import migrations

from hq.platform.application.approval_subjects import fingerprint
from hq.platform.application.capability_renames import CAPABILITY_ROWS

# The part of a finding's key that names a section: the one it is about, and the one a
# machine's or a repository's stood under before it joined the others of the infrastructure.
SECTIONS = (
    (":section:hq.infrastructure", ":section:hq.records"),
    (":section:hq.estate", ":section:hq.infrastructure"),
    ("hq.estate:finding:machine-offline", "hq.infrastructure:finding:machine-offline"),
    *(
        (f"hq.projects:finding:{rule}", f"hq.infrastructure:finding:{rule}")
        for rule in ("github-waiting", "github-failing", "github-unverified", "github-alerts", "github-posture")
    ),
)
RESOURCES = (("infrastructure", "records"), ("estate", "infrastructure"))
SOURCES = tuple((f"estate.{name}", f"infrastructure.{name}") for name in ("certificates", "registrations"))
# Each value of UpstreamReading keyed by a finding's key.
LOOKS = ("notifications.first-seen", "notifications.first-seen.missed")
# The commands whose held payload names a notification or a calendar source.
NAMING = ("notification.dismiss", "notification.restore", "calendar.source.choose")
KEY_LENGTH = 200


def _backwards(pairs):
    return tuple((new, old) for old, new in reversed(pairs))


def _in_key(key, pairs):
    for old, new in pairs:
        key = re.sub(rf"{re.escape(old)}(?=:|$)", new, key)
    return key


def _in_payload(value, sections, sources):
    if isinstance(value, dict):
        return {
            _in_payload(key, sections, sources): _in_payload(each, sections, sources) for key, each in value.items()
        }
    if isinstance(value, list):
        return [_in_payload(each, sections, sources) for each in value]
    return _in_key(dict(sources).get(value, value), sections) if isinstance(value, str) else value


def _moving(sections, resources, sources):
    def move(apps, _schema_editor):
        dismissed = apps.get_model("core", "DismissedNotification").objects
        # A section at a time over every row, so no key arrives while its old holder still has it.
        for pair in sections:
            for row in dismissed.filter(key__contains=pair[0]):
                row.key = _in_key(row.key, (pair,))[:KEY_LENGTH]
                row.save(update_fields=["key"])
        for look in apps.get_model("core", "UpstreamReading").objects.filter(key__in=LOOKS):
            look.value = {_in_key(key, sections): at for key, at in look.value.items()}
            look.save(update_fields=["value"])
        for run in apps.get_model("control_plane", "WorkflowInstance").objects.filter(finding__contains=":section:"):
            run.key, run.finding = _in_key(run.key, sections), _in_key(run.finding, sections)
            run.save(update_fields=["key", "finding"])
        held = apps.get_model("control_plane", "ApprovalRequest").objects
        for asked in held.filter(state="pending", capability__in=NAMING):
            asked.payload = _in_payload(asked.payload, sections, sources)
            asked.content_fingerprint = fingerprint(asked.capability, asked.target, asked.payload, asked.baseline)
            asked.save(update_fields=["payload", "content_fingerprint"])
        documents = apps.get_model("search_index", "SearchDocument").objects
        for old, new in resources:
            held.filter(state="pending", resource_kind=old).update(resource_kind=new)
            documents.filter(scope=old).update(scope=new)
        renamed = dict(sources)
        for chosen in apps.get_model("calendars", "Preference").objects.all():
            chosen.choices = {renamed.get(source, source): shown for source, shown in chosen.choices.items()}
            chosen.save(update_fields=["choices"])

    return move


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0003_notifications"),
        ("calendars", "0001_squashed_0006_weekdays_message"),
        ("search_index", "0001_squashed_0013_records_in_their_pages_words"),
        CAPABILITY_ROWS,
    ]

    operations = [
        migrations.RunPython(
            _moving(SECTIONS, RESOURCES, SOURCES),
            _moving(*map(_backwards, (SECTIONS, RESOURCES, SOURCES))),
        ),
    ]
