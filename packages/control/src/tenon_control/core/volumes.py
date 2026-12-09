from django.utils.translation import gettext_lazy as tr
import json
import logging
from typing import NoReturn
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, F, Q, When
from django.db.models.functions import Greatest
from django.utils import timezone
from tenon_contracts.messages import Operation
from tenon_control.core.accounts.models import UserProfile
from tenon_control.core.retention.models import EnvironmentSnapshot, VolumeAllocation
from tenon_control.core.requests.models import ResourceRequest
from tenon_control.core.nodes.models import StoragePool
from tenon_control.slots.gateway import NodeCommandError
from .services import ACTIVE, TERMINAL, audit

log = logging.getLogger(__name__)

DISCARD_PENDING = "volume_discard_pending"
RESIZING = "resizing"
RESIZE_INTENT = "control_resize"
USES_SOURCE_VOLUME = Q(volumeallocation__isnull=True) | Q(volumeallocation__state__in=["copy_pending", "copying"])
BUSY_REQUEST = Q(status__in=ACTIVE | {"submitted"}) | Q(workspace__cleanup_complete=False)


def home_volume(user_id, node_id):
    return VolumeAllocation.objects.filter(user_id=user_id, node_id=node_id, kind="home").exclude(
        state="deleted"
    ).first()


def resize_problem(code) -> NoReturn:
    from tenon_control.services.errors import message

    raise ValidationError(message(code), code=code)


def resize_intents(node_id):
    return VolumeAllocation.objects.filter(node_id=node_id, state=RESIZING).values_list(
        f"handoff__metadata__{RESIZE_INTENT}", flat=True,
    )


def resize_reserved_gib(pool):
    return sum(intent["reserved_gib"] for intent in resize_intents(pool.node_id) if intent["pool_id"] == pool.pk)


def volume_resize_error(volume):
    try:
        error = json.loads(volume.deletion_error) if volume.deletion_error else {}
    except ValueError:
        return None
    return error.get("resize_error") if isinstance(error, dict) else None


def related_requests(volume):
    requests = ResourceRequest.objects.filter(node_id=volume.node_id, user_id=volume.user_id)
    if volume.kind == "work":
        if volume.request_id is None:
            return requests.none()
        requests = requests.filter(
            Q(pk=volume.request_id)
            | Q(source_environment_id=volume.request_id) & USES_SOURCE_VOLUME
        )
    return requests


def volume_busy(volume):
    if volume.state == RESIZING:
        return True
    requests = related_requests(volume)
    return (
        requests.filter(BUSY_REQUEST).exists()
        or EnvironmentSnapshot.objects.filter(source__in=requests, status__in=["pending", "working"]).exists()
    )


@transaction.atomic
def request_volume_deletion(pk, actor):
    if actor is not None and (not actor.is_staff):
        raise ValidationError(tr("Administrator permission is required."))
    volume = VolumeAllocation.objects.select_for_update().get(pk=pk)
    if volume.state == RESIZING:
        resize_problem("volume_resize_pending")
    if volume.state in {"deleted", "deleting"}:
        return
    if actor is None:
        if volume.kind != "work":
            raise ValidationError(tr("Home volume deletion requires an administrator."))
        if volume.state != "bound" or not volume.retain_until or volume.retain_until > timezone.now():
            return
    if volume_busy(volume):
        if actor is None:
            return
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
        # Keep a failed resize's original attachment and error available to the administrator.
        if candidate.busy or volume_resize_error(candidate):
            continue
        pk, user_id = candidate.pk, candidate.user_id
        with transaction.atomic():
            volume = lock_idle_candidate(candidates, pk, user_id)
            if volume is None:
                continue
            if volume.deletion_error != DISCARD_PENDING:
                volume.deletion_error = DISCARD_PENDING
                volume.save(update_fields=["deletion_error"])
        # A node may still be deleting the claim after a pending or lost reply.
        # Keep the discard intent durable until the node confirms the outcome.
        with transaction.atomic():
            volume = lock_idle_candidate(candidates.filter(deletion_error=DISCARD_PENDING), pk, user_id)
            if volume is None:
                continue
            try:
                result = gateway.request(
                    node, Operation.STORAGE_DISCARD_UNBOUND, volume_id=str(pk), owner=str(user_id),
                    allow_missing=not volume.handoff,
                )
            except NodeCommandError as exc:
                if exc.message.code != "operation.pending":
                    log.warning("Unbound volume check failed for %s: %s", pk, exc.message.code)
                continue
            if result.get("discarded") is True:
                finish_volume_deletion(volume)
            elif result.get("discarded") is False:
                if volume.handoff:
                    volume.handoff.setdefault("metadata", {})["preserve_unbound"] = True
                volume.deletion_error = ""
                volume.save(update_fields=["handoff", "deletion_error"])


def lock_idle_candidate(candidates, pk, user_id):
    UserProfile.objects.select_for_update().get(user_id=user_id)
    volume = candidates.select_for_update(of=("self",)).filter(pk=pk).first()
    return volume if volume is not None and not volume_busy(volume) and not volume_resize_error(volume) else None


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
        BUSY_REQUEST | Q(snapshots__status__in=["pending", "working"])
    ).annotate(
        shared_source=Case(When(USES_SOURCE_VOLUME, then=F("source_environment_id")))
    ).distinct()
    (busy_users, busy_requests) = (set(), set())
    for user_id, node_id, pk, source in requests.values_list(
        "user_id", "node_id", "pk", "shared_source"
    ):
        busy_users.add((user_id, node_id))
        busy_requests.add((user_id, node_id, pk))
        if source is not None:
            busy_requests.add((user_id, node_id, source))
    for volume in volumes:
        volume.busy = (
            volume.state == RESIZING
            or ((volume.user_id, volume.node_id) in busy_users if volume.kind == "home"
                else (volume.user_id, volume.node_id, volume.request_id) in busy_requests)
        )
