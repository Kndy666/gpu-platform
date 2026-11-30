"""Resource classification and metadata for node capabilities."""

from collections.abc import Collection

from django.utils.translation import get_language, gettext_lazy as tr
from tenon_contracts.texts import LocalizedText
from tenon_control.core.nodes.models import ComputeNode
from tenon_control.core.quotas.models import RegisteredResource


def accelerator_module(node: ComputeNode):
    return next((module for module in node.capabilities.get("modules", []) if module["slot"] == "gpu"), {})


def accelerator_resource_keys(node: ComputeNode) -> list[str]:
    return [resource["key"] for resource in accelerator_module(node).get("resources", [])]


def is_host_task_resource(key: str, definition: RegisteredResource, accelerator_keys: Collection[str]) -> bool:
    return definition.accounting == "task" and not definition.allocation_group and key not in accelerator_keys


def accelerator_texts(node):
    texts = accelerator_module(node).get("texts", {})
    defaults = {
        "device_label": "GPU",
        "device_memory_label": tr("GPU memory"),
        "device_details_label": tr("GPU allocations"),
    }
    keys = {
        "device_label": "gpu.device_label",
        "device_memory_label": "gpu.memory_label",
        "device_details_label": "gpu.details_label",
    }
    return {
        key: LocalizedText.model_validate(texts[keys[key]]).resolve(get_language() or "en")
        if keys[key] in texts
        else str(default)
        for key, default in defaults.items()
    }


def exclusive_accelerators(node):
    return any(resource["unit"] == "count" for resource in accelerator_module(node).get("resources", []))


def allocation_snapshot(node, gpus):
    if not gpus:
        return {}
    from tenon_control.core.nodes.models import SystemObservation

    observation = SystemObservation.objects.filter(node=node, name="gpu_inventory").first()
    inventory = {device["uuid"]: device["name"] for device in observation.data["devices"]} if observation else {}
    exclusive = exclusive_accelerators(node)
    return {"gpu": gpus, "devices": {
        entry["device_id"]: {"model": inventory.get(entry["device_id"]), "exclusive": exclusive}
        for entry in gpus
    }}
