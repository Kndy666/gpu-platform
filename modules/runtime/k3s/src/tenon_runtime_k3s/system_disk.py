"""System disk headroom and task usage from the local kubelet."""

from decimal import Decimal
from pathlib import Path
import re
import subprocess

from pydantic import ValidationError

from tenon_contracts.resources import SystemDiskUsage
from .manifests import name_for


GIB = 2**30
SYSTEM_STORAGE = "system_storage"
DEFAULT_SYSTEM_STORAGE = Decimal(5)


def root_disk_name(mountinfo=Path("/proc/1/mountinfo"), devices=Path("/sys/dev/block")):
    try:
        mounts = mountinfo.read_text().splitlines()
    except OSError:
        return "/"

    for line in reversed(mounts):
        mount, _, filesystem = line.partition(" - ")
        fields, info = mount.split(), filesystem.split()
        if len(fields) < 5 or fields[4] != "/" or len(info) < 2:
            continue
        source = Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), info[1]))
        if source.parent in {Path("/dev"), Path("/dev/mapper")} and source.name != "root":
            return source.name
        try:
            return (devices / fields[2]).readlink().name or "/"
        except OSError:
            return "/"
    return "/"


def task_usage(summary, pods, requests):
    identifiers = {}
    for pod in pods:
        meta = pod["metadata"]
        labels = meta.get("labels", {})
        task = meta.get("annotations", {}).get("tenon.dev/task")
        identifier = meta.get("uid")
        if (identifier and task in requests and labels.get("app.kubernetes.io/managed-by") == "tenon"
                and labels.get("tenon.dev/task-key") == name_for(task)):
            identifiers[identifier] = task
    usage: dict[str, int] = {}
    for stats in summary.get("pods", []):
        task = identifiers.get(stats.get("podRef", {}).get("uid"))
        used = (stats.get("ephemeral-storage") or {}).get("usedBytes")
        if task is not None and isinstance(used, int) and used >= 0:
            usage[task] = usage.get(task, 0) + used
    return usage


def sample(client, nodes, allocatable, requests, *, pods=None):
    if len(nodes) != 1 or not nodes[0].get("metadata", {}).get("name"):
        return None
    node = nodes[0]
    try:
        summary = client.stats_summary(node["metadata"]["name"])
        fs = summary["node"]["fs"]
        capacity, free, used = (fs[field] for field in ("capacityBytes", "availableBytes", "usedBytes"))
        healthy = capacity > 0 and not node.get("spec", {}).get("unschedulable", False) and not any(
            (condition["type"], condition["status"]) in {("Ready", "False"), ("Ready", "Unknown"), ("DiskPressure", "True")}
            for condition in node["status"].get("conditions", [])
        )
        if requests and pods is None:
            pods = client.list("pods", "app.kubernetes.io/managed-by=tenon")
        usage = task_usage(summary, pods, requests) if requests else {}
        outstanding = sum(max(0, int(size * GIB) - usage.get(task, 0)) for task, size in requests.items())
        allocatable_bytes = int(allocatable * GIB)
        reserved = sum(int(size * GIB) for size in requests.values())
        headroom = max(0, capacity - allocatable_bytes)
        available = max(0, min(allocatable_bytes - reserved, free - headroom - outstanding))
        return SystemDiskUsage(
            name=root_disk_name(),
            capacity_bytes=capacity, free_bytes=free, used_bytes=used, available_bytes=available if healthy else 0,
            healthy=healthy, observed_at=fs["time"], task_requests_gib=requests, task_used_bytes=usage,
        )
    except (AttributeError, KeyError, TypeError, ValidationError, OSError, subprocess.SubprocessError):
        return None
