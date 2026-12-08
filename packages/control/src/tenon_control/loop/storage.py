from django.utils import timezone
from tenon_contracts.handoffs import VolumeRequest
from tenon_contracts.messages import Operation
from tenon_control.core.retention.models import VolumeAllocation
from tenon_control.core.volumes import (
    DISCARD_PENDING, collect_unbound_volumes, collect_volume_deletions, request_volume_deletion, volume_busy,
)
from tenon_control.slots.gateway import NodeCommandError


def sync_storage(gateway, node):
    collect_unbound_volumes(gateway, node)
    volumes = VolumeAllocation.objects.filter(node=node, state__in=["reserved", "bound"]).exclude(
        deletion_error=DISCARD_PENDING
    )
    for volume in volumes.select_related("user"):
        try:
            if volume.handoff:
                if str(volume.handoff["size_gib"]) == str(volume.size_gib):
                    continue
                result = gateway.request(
                    node,
                    Operation.STORAGE_RESIZE,
                    volume_id=str(volume.pk),
                    owner=str(volume.user_id),
                    size_gib=volume.size_gib,
                )
            else:
                if not volume_busy(volume):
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
