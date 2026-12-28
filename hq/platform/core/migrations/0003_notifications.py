"""Move what is stored of the list of what needs doing to its one name, Notifications."""

from django.db import migrations, models

from hq.platform.application.capability_renames import CAPABILITY_ROWS, RenameCapabilities

LOOKS = {
    "attention.first-seen": "notifications.first-seen",
    "attention.first-seen.missed": "notifications.first-seen.missed",
}
PERMISSION = ("set_aside_action_items", "dismiss_notifications")


def _renames(looks, old, new):
    def move(apps, _schema_editor):
        readings = apps.get_model("core", "UpstreamReading").objects
        for was, name in looks.items():
            readings.filter(key=was).update(key=name)
        for agent in apps.get_model("core", "AgentIdentity").objects.all():
            if old in agent.granted:
                agent.granted = sorted(new if each == old else each for each in agent.granted)
                agent.save(update_fields=["granted"])

    return move


class Migration(migrations.Migration):
    dependencies = [("core", "0002_sections_are_switched"), CAPABILITY_ROWS]

    operations = [
        RenameCapabilities(
            {"action_item.set_aside": "notification.dismiss", "action_item.restore": "notification.restore"}
        ),
        migrations.RunPython(
            _renames(LOOKS, *PERMISSION),
            _renames({name: was for was, name in LOOKS.items()}, *reversed(PERMISSION)),
        ),
        migrations.RenameModel("ActionItemRead", "DismissedNotification"),
        migrations.RemoveConstraint("DismissedNotification", "unique_action_item_read"),
        migrations.AddConstraint(
            "DismissedNotification",
            models.UniqueConstraint(fields=("user", "key"), name="unique_dismissed_notification"),
        ),
    ]
