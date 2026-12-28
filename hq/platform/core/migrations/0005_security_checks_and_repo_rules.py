"""Move what is stored under a finding rule's old name, under Repo rules' old section id, and
under the words of a Pocket ID setting that changed, to its new one."""

import re

from django.db import migrations

from hq.platform.application.approval_subjects import fingerprint
from hq.platform.application.capability_renames import CAPABILITY_ROWS

RULES = (("posture-unmet", "security-check-unmet"), ("github-posture", "repo-rules"))
SECTION = ("hq.posture", "hq.repo-rules")
# What a changed Pocket ID setting was keyed by, its owner and its claim in words, and its key
# now. Two claims of one owner have one key, so the way back leaves each as it is.
SETTINGS = (
    *(
        (f"{owner}: {claim}.*", f"{key}:{setting}")
        for owner, key in (("HQ's sign-in client", "sign-in"), ("HQ's manager client", "manager"))
        for claim, setting in (
            ("Pocket ID (?:takes a key HQ does not sign with|lacks HQ's key)", "keys"),
            ("Replay protection is off", "replay"),
            ("Holds (?:a secret|secrets) HQ does not use", "secrets"),
        )
    ),
    ("Pocket ID's default claim-mapping policy: .*", "default-policy:claims"),
    ("(.+)'s claim-mapping policy: .*", r"agent:\g<2>:claims"),
)
# Each value of UpstreamReading keyed by a finding's key.
LOOKS = ("notifications.first-seen", "notifications.first-seen.missed")
# The commands whose held payload names a notification.
NAMING = ("notification.dismiss", "notification.restore")
KEY_LENGTH = 200


def _in_key(key, rules, section, settings):
    """``key`` with the rule it is of, or whose check could not run, the section it is about, and the
    Pocket ID setting it names, by their new names."""

    for old, new in rules:
        key = re.sub(rf"((?:^|:)finding:(?:check-could-not-run::)?){re.escape(old)}(?=:|$)", rf"\g<1>{new}", key)
    for old, new in settings:
        key = re.sub(rf"(finding:pocket-id-drifted:resource:pocket-id-api:){old}$", rf"\g<1>{new}", key)
    old, new = section
    return re.sub(rf"(^|:section:){re.escape(old)}(?=:|$)", rf"\g<1>{new}", key)


def _in_payload(value, *names):
    if isinstance(value, dict):
        return {_in_key(key, *names): _in_payload(each, *names) for key, each in value.items()}
    if isinstance(value, list):
        return [_in_payload(each, *names) for each in value]
    return _in_key(value, *names) if isinstance(value, str) else value


def _moving(*names):
    def move(apps, _schema_editor):
        dismissed = apps.get_model("core", "DismissedNotification").objects
        for row in dismissed.order_by("-read_at"):
            if (key := _in_key(row.key, *names)[:KEY_LENGTH]) == row.key:
                continue
            # Of a person's two that are one now, the later stands.
            if dismissed.filter(user=row.user_id, key=key).exists():
                row.delete()
                continue
            row.key = key
            row.save(update_fields=["key"])
        for look in apps.get_model("core", "UpstreamReading").objects.filter(key__in=LOOKS):
            look.value = {_in_key(key, *names): at for key, at in look.value.items()}
            look.save(update_fields=["value"])
        for run in apps.get_model("control_plane", "WorkflowInstance").objects.exclude(finding=""):
            key, finding = _in_key(run.key, *names), _in_key(run.finding, *names)
            if (key, finding) != (run.key, run.finding):
                run.key, run.finding = key, finding
                run.save(update_fields=["key", "finding"])
        held = apps.get_model("control_plane", "ApprovalRequest").objects
        for asked in held.filter(state="pending", capability__in=NAMING):
            asked.payload = _in_payload(asked.payload, *names)
            asked.content_fingerprint = fingerprint(asked.capability, asked.target, asked.payload, asked.baseline)
            asked.save(update_fields=["payload", "content_fingerprint"])

    return move


def _back(pair):
    return pair[1], pair[0]


class Migration(migrations.Migration):
    dependencies = [("core", "0004_infrastructure_and_records"), CAPABILITY_ROWS]

    operations = [
        migrations.RunPython(_moving(RULES, SECTION, SETTINGS), _moving(tuple(map(_back, RULES)), _back(SECTION), ())),
    ]
