"""Project system disk observations and live task reservations."""

from datetime import timedelta
from decimal import Decimal
from uuid import UUID

from django.db.models import Q
from django.utils import timezone

from gpu_platform_contracts.resources import SystemDiskUsage
from gpu_platform_control.core.nodes.models import SystemObservation
from gpu_platform_control.core.policies import SYSTEM_STORAGE
from gpu_platform_control.core.quotas.models import ResourceReservation
from gpu_platform_control.core.requests.models import ResourceRequest
from gpu_platform_control.core.services import ACTIVE


GIB = 2**30
SYSTEM_DISK = "system_disk"
MAX_AGE = timedelta(minutes=2)


def reservations(node_id=None, *, exclude=None):
    rows = ResourceReservation.objects.filter(resource_id=SYSTEM_STORAGE)
    if node_id is not None:
        rows = rows.filter(node_id=node_id)
    if exclude is not None:
        rows = rows.exclude(subject=exclude)
    result = {}
    for node, task, amount in rows.values_list("node_id", "subject", "amount"):
        amounts = result.setdefault(node, {})
        amounts[task] = amounts.get(task, Decimal(0)) + amount
    return result


def system_observations(node_id=None):
    rows = SystemObservation.objects.filter(name=SYSTEM_DISK).select_related("node")
    if node_id is not None:
        rows = rows.filter(node_id=node_id)
    return {row.node_id: (row.node, SystemDiskUsage.model_validate(row.data)) for row in rows}


def fresh(disk, node):
    return node.enabled and node.state != "offline" and disk.observed_at >= timezone.now() - MAX_AGE


def pending_gib(disk, requested):
    return sum(max(0, amount - disk.task_requests_gib.get(task, 0)) for task, amount in requested.items())


def available_gib(disk, requested):
    return max(Decimal(0), Decimal(disk.available_bytes) / GIB - pending_gib(disk, requested))


def disk_id(node_id):
    return f"system:{node_id}"


def disk_data(node, disk, requested):
    in_service = fresh(disk, node) and disk.healthy
    occupied = disk.used_bytes + disk.free_bytes
    return {
        "id": disk_id(node.pk), "node_id": node.pk, "node_name": node.name, "kind": "system",
        "name": disk.name, "mount_path": "/", "capacity_gib": disk.capacity_bytes / GIB,
        "free_gib": disk.free_bytes / GIB, "used_gib": disk.used_bytes / GIB,
        "available_gib": float(available_gib(disk, requested)) if in_service else 0.0,
        "reserved_gib": float(sum(disk.task_requests_gib.values()) + pending_gib(disk, requested)),
        "percent": round(100 * disk.used_bytes / occupied, 1) if occupied else 0.0,
        "healthy": in_service, "observed_at": disk.observed_at,
    }


def system_disks(node_id=None):
    projected = reservations(node_id)
    return {key: disk_data(node, disk, projected.get(key, {}))
            for key, (node, disk) in system_observations(node_id).items()}


def system_volume_rows(node_id=None):
    observed = system_observations(node_id)
    amounts = reservations(node_id)
    usage = {}
    for key, (node, disk) in observed.items():
        if not fresh(disk, node):
            continue
        current = amounts.setdefault(key, {})
        for identifier, quota in disk.task_requests_gib.items():
            current[identifier] = max(quota, current.get(identifier, 0))
        usage[key] = disk.task_used_bytes

    matching = Q(pk__in=[])
    for key, requests in amounts.items():
        identifiers = []
        for identifier in requests:
            try:
                identifiers.append(UUID(identifier))
            except ValueError:
                continue
        matching |= Q(node_id=key, pk__in=identifiers)
    tasks = ResourceRequest.objects.filter(matching).select_related("node", "user", "workspace")

    def serialize(task):
        identifier = str(task.pk)
        workspace = getattr(task, "workspace", None)
        observation = observed.get(task.node_id)
        stopping = task.status not in ACTIVE or bool(workspace and (workspace.stop_requested or workspace.ended_at))
        return {
            "id": identifier, "kind": "system", "node_id": task.node_id, "node_name": task.node.name,
            "user_id": task.user_id, "username": task.user.username, "request_id": identifier,
            "request_name": task.purpose, "pool_id": disk_id(task.node_id),
            "pool_name": observation[1].name if observation else "/",
            "size_gib": float(amounts.get(task.node_id, {}).get(identifier, 0)),
            "used_bytes": usage.get(task.node_id, {}).get(identifier),
            "state": "stopping" if stopping else "running" if task.status == "running" else "reserved",
            "busy": True, "managed_by": "task", "can_delete": False,
        }

    return tasks.order_by("user__username", "node_id", "pk"), serialize
