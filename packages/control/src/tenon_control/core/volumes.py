from django.utils.translation import gettext_lazy as tr
import logging
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Greatest
from tenon_contracts.messages import Operation
from tenon_control.core.accounts.models import UserProfile
from tenon_control.core.retention.models import EnvironmentSnapshot, VolumeAllocation
from tenon_control.core.requests.models import ResourceRequest
from tenon_control.core.nodes.models import StoragePool
from tenon_control.slots.gateway import NodeCommandError
from .services import ACTIVE, TERMINAL, audit

log = logging.getLogger(__name__)


def related_requests(volume):
    requests = ResourceRequest.objects.filter(node_id=volume.node_id, user_id=volume.user_id)
    if volume.kind == "work":
        requests = requests.filter(
            Q(pk=volume.request_id)
            | Q(source_environment_id=volume.request_id)
            & (Q(volumeallocation__isnull=True) | Q(volumeallocation__state__in=["copy_pending", "copying"]))
        )
    return requests


def volume_busy(volume):
    requests = related_requests(volume)
    return (
        requests.filter(Q(status__in=ACTIVE | {"submitted"}) | Q(workspace__cleanup_complete=False)).exists()
        or EnvironmentSnapshot.objects.filter(source__in=requests, status__in=["pending", "working"]).exists()
    )


@transaction.atomic
def request_volume_deletion(pk, actor):
    if actor is not None and (not actor.is_staff):
        raise ValidationError(tr("Administrator permission is required."))
    volume = VolumeAllocation.objects.select_for_update().get(pk=pk)
    if volume.state in {"deleted", "deleting"}:
        return
    if actor is None and volume.kind != "work":
        raise ValidationError(tr("Home volume deletion requires an administrator."))
    if volume_busy(volume):
        raise ValidationError(tr("The volume is in use. Stop its tasks and wait for resource release."))
    (volume.state, volume.deletion_error) = ("deleting", "")
    volume.save(update_fields=["state", "deletion_error"])
    audit(
        actor,
        "volume_delete_requested",
        volume.pk,
        location=volume.location,
        kind=volume.kind,
        username=volume.user.username,
        size_gib=volume.size_gib,
    )


def finish_volume_deletion(volume):
    volume.state, volume.deletion_error = "deleted", ""
    volume.save(update_fields=["state", "deletion_error"])
    StoragePool.objects.filter(pk=volume.pool_id).update(
        reserved_gib=Greatest(F("reserved_gib") - volume.size_gib, 0)
    )
    audit(None, "volume_deleted", volume.pk, kind=volume.kind, size_gib=volume.size_gib)


def collect_unbound_volumes(gateway, node):
    # A prepared handoff can point to a Pending PVC even when its controller row is bound.
    candidates = VolumeAllocation.objects.filter(
        Q(kind="home") | Q(request__status__in=TERMINAL, request__workspace__started_at__isnull=True),
        Q(handoff__metadata__preserve_unbound__isnull=True) | Q(handoff__metadata__preserve_unbound=False),
        node=node,
        state__in=["reserved", "bound", "copy_pending", "copying"],
    )
    volumes = list(candidates)
    annotate_volume_usage(volumes)
    for candidate in volumes:
        if candidate.busy:
            continue
        pk, user_id = candidate.pk, candidate.user_id
        with transaction.atomic():
            UserProfile.objects.select_for_update().get(user_id=user_id)
            volume = candidates.select_for_update(of=("self",)).filter(pk=pk).first()
            if volume is None or volume_busy(volume):
                continue
            try:
                result = gateway.request(
                    node, Operation.STORAGE_DISCARD_UNBOUND, volume_id=str(pk), owner=str(user_id),
                    allow_missing=not volume.handoff,
                )
            except NodeCommandError as exc:
                if exc.message.code != "operation.pending":
                    volume.deletion_error = exc.message.model_dump_json()
                    volume.save(update_fields=["deletion_error"])
                continue
            if result.get("discarded") is True:
                finish_volume_deletion(volume)
            elif result.get("discarded") is False and volume.handoff:
                volume.handoff.setdefault("metadata", {})["preserve_unbound"] = True
                volume.deletion_error = ""
                volume.save(update_fields=["handoff", "deletion_error"])


def collect_volume_deletions(gateway, node):
    for volume in VolumeAllocation.objects.filter(node=node, state="deleting"):
        if volume_busy(volume):
            continue
        try:
            gateway.request(
                node, Operation.STORAGE_DELETE, volume_id=str(volume.pk), owner=str(volume.user_id)
            )
            with transaction.atomic():
                volume.refresh_from_db(from_queryset=VolumeAllocation.objects.select_for_update())
                if volume.state != "deleting" or volume_busy(volume):
                    continue
                if volume.kind == "work":
                    ResourceRequest.objects.filter(pk=volume.request_id).update(status="cleaned")
                finish_volume_deletion(volume)
        except Exception as exc:
            VolumeAllocation.objects.filter(pk=volume.pk, state="deleting").update(
                deletion_error=type(exc).__name__
            )


def annotate_volume_usage(volumes):
    owners = {volume.user_id for volume in volumes}
    requests = ResourceRequest.objects.filter(user_id__in=owners).filter(
        Q(status__in=ACTIVE | {"submitted"}) | Q(workspace__cleanup_complete=False)
    )
    (busy_users, busy_requests) = (set(), set())
    for user_id, node_id, pk, source in requests.values_list(
        "user_id", "node_id", "pk", "source_environment_id"
    ):
        busy_users.add((user_id, node_id))
        busy_requests.update({pk, source})
    for user_id, node_id, source in EnvironmentSnapshot.objects.filter(
        source__user_id__in=owners, status__in=["pending", "working"]
    ).values_list("source__user_id", "source__node_id", "source_id"):
        busy_users.add((user_id, node_id))
        busy_requests.add(source)
    for volume in volumes:
        volume.busy = (
            (volume.user_id, volume.node_id) in busy_users
            if volume.kind == "home"
            else volume.request_id in busy_requests
        )
