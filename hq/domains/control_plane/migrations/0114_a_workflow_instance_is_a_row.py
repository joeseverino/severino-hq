"""Each time through a workflow is a row, and its work names the one it is of.

Every filing already made is turned into its instance once. Work filed under
several keys (each app of one pull request) is one instance's, so keys that
share work become one, under the first. Work filed in several workflows is of
the one that carries it furthest, and one a finding started keeps that
finding. An instance whose work waits, runs or
ended within a day stays open, and HQ closes it by its own steps; any other
ended with its last work, which is what its steps say.
"""

import uuid
from datetime import timedelta

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models

import hq_sdk.rules

# How many rows one write takes, so none holds the database for long.
_BATCH = 500
# How long after its work an instance may still wait on a reading.
_SETTLING = timedelta(days=1)


def _groups(filings):
    """The filings of each instance, by its workflow and first key: keys that share work are one instance's."""

    names, under = {}, {}
    for each in filings:
        under.setdefault((each.sequence, each.operation_id or each.approval_id), []).append((each.sequence, each.key))
    for shared in under.values():
        first = _named(names, shared[0])
        for name in shared[1:]:
            if (other := _named(names, name)) != first:
                names[other] = first
    groups = {}
    for each in filings:
        groups.setdefault(_named(names, (each.sequence, each.key)), []).append(each)
    return groups


def _yields(filing):
    """How soon work gives this workflow up for another it is filed in too."""

    return {"finding_run": 1, "change": 2}.get(filing.sequence, 0)


def _work(filing):
    return filing.operation_id, filing.approval_id


def _named(names, name):
    while name in names:
        name = names[name]
    return name


def _carried(work):
    """What an update carried in its operations' ``then``, as its instance does."""

    names, moves = {}, []
    for each in work:
        then = (each.input or {}).get("then") or {}
        for name in ("repository", "pull_request", "branch"):
            if then.get(name):
                names.setdefault(name, str(then[name]))
        for app, target in then.get("targets") or ():
            tag = str(target).partition("@")[0].rpartition("/")[2].partition(":")[2]
            move = {"what": str(app), "after": tag, "pin": str(target)}
            if move not in moves:
                moves.append(move)
    return {"names": names, "moves": moves} if names else {}


def _title(sequence, key, carried, work, asked):
    if carried.get("moves"):
        *first, last = dict.fromkeys(each["what"] for each in carried["moves"])
        return f"Update {', '.join(first)} and {last}" if first else f"Update {last}"
    if sequence == "restart":
        return f"Restart {key.partition('@')[0].partition(':')[2]}"
    if work:
        record = work[0].resource
        said = work[0].get_action_display()
        return f"{said} {record.key}" if record is not None else said
    return f"{asked[0].capability} {asked[0].target}".strip()


def _step(title, by, state, ended, note="", held="", url=""):
    ended = ended.isoformat() if ended else None
    return {"title": title, "by": by, "state": state, "ended": ended, "note": note, "held": held, "url": url}


def _steps(work, asked):
    """Its work, each a step, or the requests it holds alone."""

    if work:
        return [
            _step(
                each.get_action_display(),
                "host",
                "done" if each.state == "succeeded" else "failed",
                each.completed_at,
                url=f"/jobs/runs/{each.pk}/",
            )
            for each in work
        ]
    return [
        _step(
            "Approval",
            "person",
            "done" if each.state == "approved" else "failed",
            each.decided_at,
            each.decision_note,
            str(each.pk),
        )
        for each in asked
    ]


def _open_as_rows(apps, _schema_editor):
    Filing = apps.get_model("control_plane", "Filing")
    Instance = apps.get_model("control_plane", "WorkflowInstance")
    filings = list(Filing.objects.select_related("operation__resource", "approval").order_by("pk"))
    now = django.utils.timezone.now()
    best = {}
    for each in filings:
        best[_work(each)] = min(_yields(each), best.get(_work(each), 2))
    ours = [each for each in filings if _yields(each) == best[_work(each)]]
    pressed = {_work(each): each.key for each in filings if _yields(each) == 1 > best[_work(each)]}
    made, runs, holds = [], {}, {}
    for (sequence, key), group in _groups(ours).items():
        filed = [each for each in group if each.operation_id not in runs and each.approval_id not in holds]
        if not filed:
            continue
        work = list({each.operation_id: each.operation for each in filed if each.operation_id}.values())
        asked = list({each.approval_id: each.approval for each in filed if each.approval_id}.values())
        carried = _carried(work) if sequence == "app_update" else {}
        ends = [each.completed_at for each in work]
        ends += [None if each.state == "pending" else each.decided_at or each.expires_at for each in asked]
        ended = max(ends) if None not in ends and max(ends) < now - _SETTLING else None
        people = [each for each in (*asked, *work) if each.requested_interface not in ("controller", "internal")]
        row = Instance(
            workflow=sequence,
            key=key,
            title=_title(sequence, key, carried, work, asked),
            asked_by=people[0].requested_actor if people else "",
            finding=next((pressed[_work(each)] for each in filed if _work(each) in pressed), ""),
            carries=carried,
            opened_at=min(each.created_at for each in (*work, *asked)),
            ended_at=ended,
            steps=_steps(work, asked) if ended is not None else [],
        )
        made.append(row)
        runs.update({each.pk: each for each in work})
        holds.update({each.pk: each for each in asked})
        for each in (*work, *asked):
            each.instance = row
    Instance.objects.bulk_create(made, batch_size=_BATCH)
    for model, found in (("OperationRequest", runs), ("ApprovalRequest", holds)):
        apps.get_model("control_plane", model).objects.bulk_update(found.values(), ["instance"], batch_size=_BATCH)


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0113_a_deploy_environment_says_its_branches_in_a_word"),
    ]

    operations = [
        migrations.CreateModel(
            name="WorkflowInstance",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("workflow", models.CharField(max_length=64)),
                ("key", models.CharField(max_length=253)),
                ("title", models.TextField(blank=True)),
                ("asked_by", models.CharField(blank=True, max_length=200)),
                ("finding", models.CharField(blank=True, max_length=300)),
                ("carries", models.JSONField(blank=True, default=dict)),
                ("opened_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("ended_at", models.DateTimeField(blank=True, null=True)),
                ("steps", models.JSONField(blank=True, default=list)),
            ],
        ),
        *(
            migrations.AddField(
                model_name=model,
                name="instance",
                field=models.ForeignKey(
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name=work,
                    to="control_plane.workflowinstance",
                ),
            )
            for model, work in (("operationrequest", "operations"), ("approvalrequest", "approvals"))
        ),
        migrations.RunPython(_open_as_rows, migrations.RunPython.noop),
        migrations.DeleteModel("Filing"),
        migrations.AddIndex(
            "workflowinstance",
            models.Index(fields=["workflow", "key", "opened_at"], name="wf_instance_by_key"),
        ),
        migrations.AddIndex(
            "workflowinstance",
            models.Index(fields=["ended_at"], name="wf_instance_by_end"),
        ),
        migrations.AddConstraint(
            "workflowinstance",
            models.UniqueConstraint(
                condition=models.Q(("ended_at__isnull", True)),
                fields=("workflow", "key"),
                name="one_open_instance_per_workflow_and_key",
            ),
        ),
        migrations.AddConstraint(
            "workflowinstance",
            hq_sdk.rules.Rule(
                condition=models.Q(("ended_at__isnull", False), ("steps", []), _connector="OR"),
                field="steps",
                name="open_instance_keeps_no_steps",
                violation_error_message="An open instance's steps are read live, never stored.",
            ),
        ),
    ]
