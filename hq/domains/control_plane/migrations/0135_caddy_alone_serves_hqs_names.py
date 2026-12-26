from django.db import migrations
from django.db.models import Q
from django.utils import timezone

# A site is its line in git: a record of the first kind stands only while a
# publish runs. HQ manages no Nginx Proxy Manager, so it keeps no record of the
# second, and installs no certificate a person hands it.
FORGOTTEN = ("caddy.route", "npm.proxy_host", "tls.uploaded_certificate")
CAPABILITIES = ("certificate.upload", "infrastructure.resource.uploads.allow")
READ = "npm."
CERTIFICATE = "tls.certificate"
TARGET = "tls.delivery_target"
NPM = "npm"
# What only Nginx Proxy Manager, or the file a route was written to, read of a target.
TARGET_FIELDS = ("certificate_directory", "discover_covered_hosts")
STATUS_FIELDS = ("npm_certificate_id", "npm_certificate_identity", "npm_certificate_ids")


def forget(apps, _schema_editor):
    """Delete each record of a forgotten kind and each delivery target in Nginx
    Proxy Manager, their past operations kept with their record unset, those
    that wait ended, and any call held for one settled, since none could be
    made. Its connection and readings go too. What names one is left without
    it, but a certificate installed nowhere else, which keeps the name its page
    says is no target."""

    now = timezone.now()
    resources = apps.get_model("control_plane", "ManagedResource").objects
    targets = [target for target in resources.filter(kind=TARGET) if target.spec.get("kind") == NPM]
    places = {target.spec.get("connection_ref") for target in targets}
    gone = resources.filter(Q(kind__in=FORGOTTEN) | Q(pk__in=[target.pk for target in targets]))
    apps.get_model("control_plane", "OperationRequest").objects.filter(resource__in=gone, state="queued").update(
        state="cancelled", completed_at=now
    )
    gone.delete()

    approvals = apps.get_model("control_plane", "ApprovalRequest").objects.filter(state="pending")
    asked = [
        held.pk
        for held in approvals
        if held.resource_kind in FORGOTTEN
        or held.capability in CAPABILITIES
        or (held.resource_kind in (CERTIFICATE, TARGET) and _names(held.payload, places))
    ]
    approvals.filter(pk__in=asked).update(state="stale", decided_at=now)

    for target in resources.filter(kind=TARGET):
        if _dropped(target.spec, TARGET_FIELDS):
            target.save(update_fields=["spec"])
    owned = {(target.spec.get("certificate_resource"), target.spec.get("name")) for target in targets}
    for certificate in resources.filter(kind=CERTIFICATE):
        spec, status = certificate.spec, certificate.status
        spec["install_on"] = [ref for ref in spec["install_on"] if ref not in places] or spec["install_on"]
        _dropped(status, STATUS_FIELDS)
        # A target's own name is its owning certificate's; any other is named after itself.
        consumers = {name for key, name in owned if key == certificate.key} | {f"{spec['certificate_name']}-{NPM}"}
        for said in ("consumers", "unreachable_consumers"):
            if said in status:
                status[said] = [each for each in status[said] if each["consumer"] not in consumers]
        if "consumers" in status:
            status["verified_domains"] = sorted(each["domain"] for each in status["consumers"])
        certificate.save(update_fields=["spec", "status"])

    for model in ("ProviderInventory", "NotManaged"):
        apps.get_model("control_plane", model).objects.filter(kind__startswith=READ).delete()
    apps.get_model("control_plane", "CapabilityRule").objects.filter(capability__in=CAPABILITIES).delete()
    apps.get_model("control_plane", "ProviderConnection").objects.filter(provider=NPM).delete()


def _names(payload, places):
    """Whether a held call declares a target in Nginx Proxy Manager, or a certificate installed on one."""

    spec = payload.get("spec") or {}
    return spec.get("kind") == NPM or not places.isdisjoint(spec.get("install_on") or ())


def _dropped(held, fields):
    return [held.pop(field) for field in fields if field in held]


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0134_a_site_is_published"),
    ]

    operations = [
        migrations.RunPython(forget, migrations.RunPython.noop),
        migrations.DeleteModel("CertificateMaterial"),
    ]
