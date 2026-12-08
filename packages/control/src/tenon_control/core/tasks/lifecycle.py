from datetime import timedelta
from django.db import transaction
from django.utils import timezone
from tenon_control.core.retention.models import TenonSettings, VolumeAllocation
from tenon_control.core.requests.models import ResourceRequest
from tenon_control.core.tasks.models import Workspace
from tenon_control.core.accounts.models import UserProfile
from ..services import audit, work_owner, volume_in_use


VOLUME_RECOVERY = "volume_recovery"


@transaction.atomic
def reserve_dispatch(req, ws):
    from ..services import policy_for

    UserProfile.objects.select_for_update().get(user=req.user)
    req.refresh_from_db(fields=["ends_at"], from_queryset=ResourceRequest.objects.select_for_update())
    ws.refresh_from_db()
    if ws.stop_requested or ws.ended_at:
        return False
    if ws.dispatch_started_at:
        return True
    if not ws.allocations.get(VOLUME_RECOVERY):
        policy = policy_for(req.user)
        if not policy.unlimited and Workspace.objects.filter(
            request__user=req.user, cleanup_complete=False, dispatch_started_at__isnull=False
        ).exclude(pk=ws.pk).count() >= policy.concurrent_tasks:
            return False
    ws.dispatch_started_at = timezone.now()
    ws.save(update_fields=["dispatch_started_at"])
    return True


@transaction.atomic
def allocate_port(ws, occupied=()):
    ws.refresh_from_db()
    if ws.ssh_port:
        return
    from tenon_control.slots.configuration import cluster_config

    settings = TenonSettings.load()
    TenonSettings.objects.select_for_update().get(pk=settings.pk)
    start, end = cluster_config().cluster.ssh_ports
    used = set(Workspace.objects.exclude(ssh_port=None).values_list("ssh_port", flat=True)) | set(occupied)
    for port in range(start, end + 1):
        if port not in used:
            ws.ssh_port = port
            ws.save(update_fields=["ssh_port"])
            return
    raise RuntimeError("login_port_pool_exhausted")


@transaction.atomic
def mark_finished(req, status, code=None, error="", ended_at=None):
    current_request = ResourceRequest.objects.select_for_update().only("ends_at").get(pk=req.pk)
    ws = Workspace.objects.select_for_update().get(request=req)
    if ws.ended_at:
        return True
    now = ended_at or timezone.now()
    if status == "expired":
        # Recheck under the write transaction: an extension may have committed
        # after this reconciler read the previous deadline.
        current_end = current_request.ends_at
        if current_end and current_end > now and current_end > req.ends_at:
            return False
    ws.ended_at, ws.exit_code, ws.error = now, code, error
    ws.save(update_fields=["ended_at", "exit_code", "error"])
    ResourceRequest.objects.filter(pk=req.pk).update(status=status)
    if not ws.dispatch_payload:
        complete_cleanup(req)
    audit(None, "finished", req.pk, status=status, exit_code=code, error=error)
    return True


@transaction.atomic
def complete_cleanup(req):
    """Release controller reservations after node cleanup or before any dispatch."""
    from tenon_control.services.resources import release_resources

    ws = Workspace.objects.select_for_update().get(request=req)
    if not ws.ended_at or ws.cleanup_complete:
        return
    ws.cleanup_complete, ws.ssh_port, ws.connection = True, None, {}
    ws.save(update_fields=["cleanup_complete", "ssh_port", "connection"])
    release_resources(req.user, str(req.pk))
    now = timezone.now()
    volume = VolumeAllocation.objects.filter(request=work_owner(req)).first()
    if volume is not None and not volume_in_use(volume, excluding=req.pk):
        VolumeAllocation.objects.filter(pk=volume.pk).update(
            retain_until=now + timedelta(days=TenonSettings.load().workspace_retention_days)
        )
    if req.source_environment_id and volume is not None and volume.request_id == req.pk:
        original = VolumeAllocation.objects.filter(request=work_owner(req.source_environment)).first()
        if original and original.state not in {"deleting", "deleted"} and not volume_in_use(original, excluding=req.pk):
            VolumeAllocation.objects.filter(pk=original.pk).update(
                retain_until=now + timedelta(days=TenonSettings.load().workspace_retention_days)
            )
