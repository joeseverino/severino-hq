from django.db import migrations

# What each says is read: where a container answers, whether it runs, and what its image is built from.
RETIRED = ("serves_ports", "hidden", "source", "on_demand", "holds_docker_socket")
SOCKET = "no-docker-socket"


def forget(apps, _schema_editor):
    """Take the retired fields off each container's record and off what was
    last observed of it. One marked as holding the Docker socket keeps that
    word as a check its job requires."""

    resources = apps.get_model("control_plane", "ManagedResource").objects.filter(kind="portainer.container")
    for resource in resources:
        spec = {name: value for name, value in resource.spec.items() if name not in RETIRED}
        if resource.spec.get("holds_docker_socket"):
            spec["by_design"] = {SOCKET: "Its job is Docker.", **(spec.get("by_design") or {})}
        status = {name: value for name, value in resource.status.items() if name not in RETIRED}
        if (spec, status) != (resource.spec, resource.status):
            resource.spec, resource.status = spec, status
            resource.save(update_fields=["spec", "status"])


class Migration(migrations.Migration):
    dependencies = [("control_plane", "0136_an_ended_workflow_says_how")]

    operations = [migrations.RunPython(forget, migrations.RunPython.noop)]
