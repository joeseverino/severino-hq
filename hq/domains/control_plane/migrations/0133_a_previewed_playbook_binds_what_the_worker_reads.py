"""A playbook HQ previews at each head is adopted with the files HQ's own worker
reads: the ones it runs, and the variables Ansible loads beside it.

An adoption held every file its ``paths`` took, which would read as a change
to each such playbook until a person adopted it again. What is kept was
adopted as it is, so a change that waits to any of it still waits.

A scan now says which files a playbook's plays pull in. One stored before
said none, so it is judged as it was until the next.
"""

from pathlib import PurePosixPath

from django.db import migrations


def bind_what_the_worker_reads(apps, schema_editor):
    for catalog in apps.get_model("control_plane", "AdoptedCatalog").objects.all():
        for procedure in catalog.procedures:
            if not procedure.get("previews_head"):
                continue
            beside = PurePosixPath(procedure["playbook"]).parent
            loaded = (f"{beside / 'group_vars'}/", f"{beside / 'host_vars'}/")
            procedure["shared"] = {path: name for path, name in procedure["shared"].items() if path.startswith(loaded)}
        # The digest names the adoption, which this leaves as it was made.
        catalog.save(update_fields=("procedures",))


def say_none_were_pulled_in(apps, schema_editor):
    for scan in apps.get_model("control_plane", "SourceProposal").objects.iterator(chunk_size=10):
        scan.procedures = [{"pulled_in": [], **each} for each in scan.procedures]
        scan.save(update_fields=("procedures",))


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0132_a_read_asked_for_is_its_row"),
    ]

    operations = [
        migrations.RunPython(bind_what_the_worker_reads, migrations.RunPython.noop),
        migrations.RunPython(say_none_were_pulled_in, migrations.RunPython.noop),
    ]
