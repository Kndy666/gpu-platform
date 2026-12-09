import json

from django.db import transaction
from django.db.models import F
from django.db.models.functions import Greatest
from django.utils import timezone
from tenon_contracts.handoffs import Volume, VolumeRequest
from tenon_contracts.messages import Operation
from tenon_control.core.nodes.models import ComputeNode, StoragePool
from tenon_control.core.retention.models import VolumeAllocation
from tenon_control.core.services import audit
from tenon_control.core.volumes import (
    DISCARD_PENDING, RESIZE_INTENT, RESIZING, collect_unbound_volumes, collect_volume_deletions,
    request_volume_deletion, volume_busy,
)
from tenon_control.slots.gateway import NodeCommandError


@transaction.atomic
def sync_resize(gateway, node_id, pk):
    node = ComputeNode.objects.select_for_update().get(pk=node_id)
    volume = VolumeAllocation.objects.select_for_update().filter(pk=pk, state=RESIZING).first()
    if volume is None:
        return
    metadata = volume.handoff["metadata"]
    intent = metadata[RESIZE_INTENT]
    target = intent["target_gib"]
    previous_size = volume.size_gib
    source_pool_id = volume.pool_id
    reserved_pool_id = intent["pool_id"]
    reservations = {reserved_pool_id: -intent["reserved_gib"]}
    detail = {"node": node.name, "size_gib": previous_size, "target_gib": target, "resize_id": intent["id"]}
    try:
        result = gateway.request(
            node, Operation.STORAGE_RESIZE, volume_id=str(pk), owner=str(volume.user_id), size_gib=target,
            resize_id=intent["id"], **({"pool": intent["pool_name"]} if target < previous_size else {}),
        )
    except NodeCommandError as exc:
        if exc.message.code == "operation.pending":
            return
        metadata.pop(RESIZE_INTENT)
        if not intent["had_metadata"]:
            volume.handoff.pop("metadata")
        volume.deletion_error = json.dumps({"resize_error": exc.message.model_dump(mode="json")})
        action = "volume_resize_failed"
        detail["error"] = exc.message.model_dump(mode="json")
    else:
        handoff = Volume.model_validate(result)
        if (
            handoff.id != str(pk) or handoff.owner != str(volume.user_id) or handoff.node_id != node.name
            or handoff.size_gib != target or handoff.form != volume.handoff["form"]
            or handoff.mount_path != volume.handoff["mount_path"] or handoff.read_only or not handoff.location
        ):
            raise ConnectionError("invalid_volume_resize_reply")
        storage_class = handoff.metadata.get("storage_class")
        destination_pool_id = reserved_pool_id
        if storage_class:
            pools = node.capabilities.get("resources", {}).get("pools", [])
            pool_name = next(
                (pool["name"] for pool in pools if pool.get("metadata", {}).get("storage_class") == storage_class),
                None,
            )
            destination_pool_id = StoragePool.objects.filter(node=node, name=pool_name).values_list(
                "pk", flat=True,
            ).first() or reserved_pool_id
        if metadata.get("preserve_unbound"):
            handoff.metadata["preserve_unbound"] = True
        volume.handoff = handoff.model_dump(mode="json")
        volume.location, volume.size_gib, volume.pool_id = handoff.location, target, destination_pool_id
        volume.deletion_error = ""
        reservations[source_pool_id] = reservations.get(source_pool_id, 0) - previous_size
        reservations[destination_pool_id] = reservations.get(destination_pool_id, 0) + target
        action = "volume_resized"
        detail["pool_id"] = destination_pool_id
    volume.state = "bound"
    volume.save(update_fields=["handoff", "location", "size_gib", "pool", "state", "deletion_error"])
    for pool_id, adjustment in reservations.items():
        if adjustment:
            StoragePool.objects.filter(pk=pool_id).update(reserved_gib=Greatest(F("reserved_gib") + adjustment, 0))
    audit(None, action, volume.pk, **detail)


def sync_storage(gateway, node):
    collect_unbound_volumes(gateway, node)
    for pk in VolumeAllocation.objects.filter(node=node, state=RESIZING).values_list("pk", flat=True):
        sync_resize(gateway, node.pk, pk)
    volumes = VolumeAllocation.objects.filter(node=node, state__in=["reserved", "bound"]).exclude(
        deletion_error=DISCARD_PENDING
    )
    for volume in volumes.select_related("user"):
        try:
            if volume.handoff or not volume_busy(volume):
                continue
            mount_path = "/home/" + volume.user.username if volume.kind == "home" else "/workspace"
            request = VolumeRequest(
                id=str(volume.pk), size_gib=volume.size_gib, kind=volume.kind, mount_path=mount_path
            )
            result = gateway.request(
                node,
                Operation.STORAGE_PREPARE,
                owner=str(volume.user_id),
                request=request.model_dump(mode="json"),
            )
            volumes.filter(pk=volume.pk).update(handoff=result, location=result["location"], state="bound")
        except NodeCommandError as exc:
            if exc.message.code != "operation.pending":
                volumes.filter(pk=volume.pk).update(deletion_error=exc.message.model_dump_json())
    for pk in VolumeAllocation.objects.filter(
        node=node, kind="work", state="bound", retain_until__lte=timezone.now()
    ).values_list("pk", flat=True):
        request_volume_deletion(pk, None)
    collect_volume_deletions(gateway, node)
