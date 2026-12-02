from django.db import migrations, models

import hq.platform.core.attribution


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0089_operations_are_filed_under_their_workflows"),
    ]

    # Added empty, then given its default: a callable default is called once
    # for the rows already there, under the migration's own binding, which
    # would put every one of them in one chain.
    operations = [
        migrations.AddField(
            model_name="inboundevent",
            name="traceparent",
            field=models.CharField(blank=True, default="", editable=False, max_length=55),
        ),
        migrations.AlterField(
            model_name="inboundevent",
            name="traceparent",
            field=models.CharField(
                blank=True, default=hq.platform.core.attribution.queued_in, editable=False, max_length=55
            ),
        ),
    ]
