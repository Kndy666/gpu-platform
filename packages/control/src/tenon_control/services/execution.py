"""Translate registered allocation metadata into standard node handoffs."""

from tenon_contracts.resources import GPURequest
from tenon_control.core.nodes.capabilities import accelerator_resource_keys
from tenon_control.core.quotas.accounting import definitions


def gpu_requests(request):
    declarations = definitions(request.node)
    keys = set(accelerator_resource_keys(request.node))
    requests = []
    for group, allocations in request.resource_allocations.items():
        selected = {key: row.resource.allocation_field for key, row in declarations.items()
                    if key in keys and row.resource.allocation_group == group and row.resource.allocation_field}
        if not selected:
            continue
        for index, allocation in enumerate(allocations):
            fields = {selected[key]: value for key, value in allocation.items() if key in selected}
            requests.append(GPURequest(device_id=f'auto:{index}', **fields))
    return requests
