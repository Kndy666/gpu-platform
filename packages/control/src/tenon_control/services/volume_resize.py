"""Admit and reserve capacity for an administrator's home volume resize."""

from datetime import timedelta
import math
from uuid import uuid4

from django.db import transaction
from django.db.models import F
from django.utils import timezone
from pydantic import ValidationError as InvalidHandoff

from tenon_contracts.handoffs import Volume, VolumeUsage
from tenon_contracts.messages import Operation
from tenon_control.core.accounts.models import UserProfile
from tenon_control.core.nodes.models import ComputeNode, StoragePool
from tenon_control.core.retention.models import VolumeAllocation
from tenon_control.core.services import ACTIVE, audit, available_volume_pools, pool_available
from tenon_control.core.volumes import (
    DISCARD_PENDING, RESIZE_INTENT, RESIZING, related_requests, resize_problem, volume_busy,
)
from tenon_control.slots.gateway import Gateway, NodeCommandError
from .boundary import find, staff_only


def can_resize_volume(volume):
    if volume.kind != "home" or volume.state != "bound" or volume.deletion_error == DISCARD_PENDING:
        return False
    try:
        handoff = Volume.model_validate(volume.handoff)
    except InvalidHandoff:
        return False
    return (
        handoff.id == str(volume.pk) and handoff.owner == str(volume.user_id)
        and handoff.node_id == volume.node.name and bool(handoff.form and handoff.location)
        and handoff.location == volume.location and handoff.size_gib == volume.size_gib > 0
        and handoff.mount_path.startswith("/home/") and not handoff.read_only
    )


@staff_only
@transaction.atomic
def request_volume_resize(actor, pk, size_gib):
    if type(size_gib) is not int or size_gib < 1:
        resize_problem("volume_resize_invalid_size")
    candidate = find(VolumeAllocation.objects.only("user_id", "node_id"), pk=pk)
    UserProfile.objects.select_for_update().get(user_id=candidate.user_id)
    node = ComputeNode.objects.select_for_update().get(pk=candidate.node_id)
    volume = find(VolumeAllocation.objects.select_for_update(), pk=pk)
    volume.node = node
    if volume.state == RESIZING:
        resize_problem("volume_resize_pending")
    if volume.deletion_error == DISCARD_PENDING:
        resize_problem(DISCARD_PENDING)
    if not can_resize_volume(volume):
        resize_problem("volume_not_resizable")
    delta = size_gib - volume.size_gib
    if delta == 0:
        resize_problem("volume_resize_same_size")
    if delta < 0:
        if volume_busy(volume):
            resize_problem("volume_resize_in_use")
        # Both volumes occupy space until the node releases the original PVC.
        amount = size_gib
        pool = next(available_volume_pools(node.pk, amount), None)
    else:
        # A task mid-dispatch may have a start payload with the original capacity.
        if related_requests(volume).filter(status__in=ACTIVE - {"running"}).exists():
            resize_problem("volume_resize_dispatching")
        amount = delta
        pool = volume.pool
        if not pool.healthy or not pool.observed_at or pool.observed_at < timezone.now() - timedelta(minutes=2):
            resize_problem("volume_resize_pool_unavailable")
        if amount > pool_available(pool):
            pool = None
    if pool is None:
        resize_problem("volume_resize_capacity_unavailable")
    StoragePool.objects.filter(pk=pool.pk).update(reserved_gib=F("reserved_gib") + amount)
    intent = {
        "id": str(uuid4()), "target_gib": size_gib, "pool_id": pool.pk, "pool_name": pool.name,
        "reserved_gib": amount, "had_metadata": "metadata" in volume.handoff,
    }
    volume.handoff.setdefault("metadata", {})[RESIZE_INTENT] = intent
    volume.state, volume.deletion_error = RESIZING, ""
    volume.save(update_fields=["handoff", "state", "deletion_error"])
    audit(actor, "volume_resize_requested", volume.pk, username=volume.user.username, node=node.name,
          size_gib=volume.size_gib, target_gib=size_gib)
    return volume


@staff_only
def inspect_volume_usage(actor, pk, *, gateway=None):
    volume = find(VolumeAllocation.objects.exclude(state="deleted").select_related("node"), pk=pk)
    unavailable = {
        "used_bytes": None,
        "capacity_bytes": None,
        "available_bytes": None,
        "recommended_min_gib": None,
        "provisioned": False,
        "mounted": False,
        "available": False,
    }
    if not volume.handoff or volume.node.state != "online":
        return unavailable
    try:
        raw = (gateway or Gateway()).request(
            volume.node,
            Operation.STORAGE_USAGE,
            volume_id=str(volume.pk),
            owner=str(volume.user_id),
        )
        usage = VolumeUsage.model_validate(raw)
    except (NodeCommandError, InvalidHandoff, OSError, RuntimeError, ValueError):
        return unavailable
    if usage.provisioned and usage.used_bytes is not None:
        # Leave headroom for ext4 reserved blocks (5%) and filesystem metadata on the target volume.
        recommended_min_gib = max(1, math.ceil((usage.used_bytes / (1024 ** 3) + 0.25) / 0.92))
    elif not usage.provisioned:
        recommended_min_gib = 1
    else:
        recommended_min_gib = None
    return {
        "used_bytes": usage.used_bytes,
        "capacity_bytes": usage.capacity_bytes,
        "available_bytes": usage.available_bytes,
        "recommended_min_gib": recommended_min_gib,
        "provisioned": usage.provisioned,
        "mounted": usage.mounted,
        "available": True,
    }
