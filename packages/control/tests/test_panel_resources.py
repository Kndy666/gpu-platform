from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.test import Client

from tenon_control.core.nodes.models import ComputeNode
from tenon_control.core.quotas.models import RegisteredResource, NodeResource, ResourceQuota
from tenon_control.core.requests.models import ResourceRequest
from tenon_control.core.tasks.models import Workspace
from tenon_control.core.retention.models import ImageArtifact
from tenon_control.services import administration
from tenon_control.services.read_models import materialize

pytestmark = pytest.mark.django_db


def test_pagination_preserves_navigation_for_materialized_collections():
    first = materialize(Paginator(list(range(31)), 25).page(1))
    last = materialize(Paginator(list(range(31)), 25).page(2))
    assert first.has_other_pages() and first.has_next() and not first.has_previous()
    assert last.has_other_pages() and last.has_previous() and not last.has_next()
    assert first.next_page_number() == 2 and last.previous_page_number() == 1
    assert list(first) + list(last) == list(range(31))


def test_admin_read_models_keep_current_quotas_and_task_allocations():
    admin = get_user_model().objects.create_user("admin", is_staff=True)
    node = ComputeNode.objects.create(name="main")
    resource = RegisteredResource.objects.create(key="cpu", unit="cores", label={"en": "CPU"})
    NodeResource.objects.create(node=node, resource=resource, total=12, used=2)
    ResourceQuota.objects.create(group=admin.profile.group, resource=resource, limit=Decimal(8))
    result = administration.groups(admin).data["groups"]
    group = next(row for row in result if row["id"] == admin.profile.group_id)
    assert Decimal(next(row for row in group["quota_rows"] if row["key"] == "cpu")["limit"]) == 8
    image = ImageArtifact.objects.create(node=node, name="fixture", reference="fixture:latest")
    request = ResourceRequest.objects.create(image=image, user=admin, node=node, purpose="sample", mode="batch",
        argv=["python", "train.py", "--name", "two words"], resource_quantities={"cpu": "2", "memory": "4", "gpu_compute": "50"},
        volume_sizes={"work": 20}, resource_allocations={"gpu": [{"gpu_compute": "50", "gpu_memory": "2"}]})
    Workspace.objects.create(request=request, allocations={"gpu": [{"device_id": "device-1"}]})
    task = materialize(request)
    assert task["cpu"] == 2 and task["memory_gib"] == 4 and task["workspace_gib"] == 20
    assert task["gpu_rows"][0]["allocation"]["device_id"] == "device-1"
    assert task["gpu_rows"][0]["compute_percent"] == 50
    assert task["command"] == "python train.py --name 'two words'"


def test_ssh_key_registration_returns_the_enabled_account_key():
    user = get_user_model().objects.create_user("key-owner")
    client = Client()
    client.force_login(user)
    from tenon_control.core.accounts.models import SSHKey
    public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIH3ys6jMEUPuJSpGJMBYoQq2XLNudnK1jhOLYa7LxolE fixture"
    response = client.post("/api/v1/keys", {"name": "fixture", "public_key": public_key},
                           content_type="application/json")
    assert response.status_code == 201
    key = SSHKey.objects.get(user=user, enabled=True)
    assert response.json()["data"]["id"] == key.pk
    assert client.get("/api/v1/keys").json()["data"]["items"][0]["fingerprint"] == key.fingerprint


def test_node_registration_persists_connection_in_cluster_configuration(tmp_path, settings, monkeypatch):
    import json
    import yaml
    from tenon_control.slots.configuration import cluster_config
    from tenon_control.slots.gateway import Gateway
    settings.TENON_CLUSTER_CONFIG = None
    path = tmp_path / "cluster.yaml"
    path.write_text(yaml.safe_dump({"hosts": {"main": {"roles": ["control", "node"]}}}))
    monkeypatch.setenv("TENON_CONFIG", str(path))
    admin = get_user_model().objects.create_user("node-admin", is_staff=True)
    gateway = Gateway()
    result = administration.nodes(admin, values={"name": "new-worker", "architecture": "amd64",
        "address": "127.0.0.1", "transport": "reverse-ssh",
        "transport_options": {"host": "127.0.0.1", "ssh_port": 2229, "identity": "fixture-key"},
        "enabled": True, "maintenance": True})
    assert result.complete
    node = ComputeNode.objects.get(name="new-worker")
    assert node.maintenance and node.enabled
    selection = gateway.configuration.hosts[node.name].slots["transport"]
    assert selection.options["ssh_port"] == 2229
    assert json.loads(cluster_config().model_dump_json())["hosts"][node.name]["architecture"] == "amd64"
    administration.nodes(admin, node.pk, values={"name": node.name, "architecture": "amd64",
        "address": "127.0.0.1", "transport": "reverse-ssh",
        "transport_options": {"host": "127.0.0.1", "ssh_port": 2230, "identity": "fixture-key"},
        "enabled": True, "maintenance": False})
    assert gateway.configuration.hosts[node.name].slots["transport"].options["ssh_port"] == 2230
    assert yaml.safe_load(path.read_text())["hosts"]["main"]["roles"] == ["control", "node"]
    cluster_config.cache_clear()



def test_request_defaults_follow_module_modes_and_batch_allocation_defaults():
    from tenon_control.services.catalog import request_options
    from tenon_control.services.resources import register_capabilities
    from tenon_contracts.messages import CapabilityReport
    from tenon_contracts.module import ModuleDescriptor
    from tenon_contracts.resources import ResourceDefinition, ResourceUsage
    from tenon_contracts.texts import LocalizedText
    user = get_user_model().objects.create_user("mode-owner")
    user.profile.resource_limits = {"unlimited": True}
    user.profile.save(update_fields=["resource_limits"])
    node = ComputeNode.objects.create(name="main")
    definitions = [
        ResourceDefinition(key="cpu", unit="cores", label=LocalizedText(en="CPU"), default={"interactive": 2, "batch": 8}),
        ResourceDefinition(key="memory", unit="GiB", label=LocalizedText(en="Memory"), default={"interactive": 4, "batch": 16}),
        ResourceDefinition(key="gpu_compute", unit="percent", label=LocalizedText(en="Compute"),
                           allocation_group="gpu", per_allocation=True, default=100),
        ResourceDefinition(key="gpu_memory", unit="GiB", label=LocalizedText(en="Memory"),
                           allocation_group="gpu", per_allocation=True, default=8),
    ]
    report = CapabilityReport(node_id=node.name, architecture="amd64",
        modules=[ModuleDescriptor(name="fixture", slot="runtime", side="node", version="1", resources=definitions)],
        resources=ResourceUsage(total={"cpu": 32, "memory": 128, "gpu_compute": 100, "gpu_memory": 24}))
    register_capabilities(node.pk, report)
    interactive = request_options(user, node.pk, "interactive")["defaults"]
    batch = request_options(user, node.pk, "batch")["defaults"]
    assert interactive["resource_quantities"] == {"cpu": "2", "memory": "4"}
    assert interactive["resource_allocations"] == {}
    assert batch["resource_quantities"] == {"cpu": "8", "memory": "16"}
    assert batch["resource_allocations"] == {"gpu": [{"gpu_compute": "100", "gpu_memory": "8"}]}



def test_notification_settings_validate_and_retain_the_delivery_secret(settings):
    from copy import deepcopy
    from django.core.exceptions import ValidationError
    from tenon_control.core.events.models import NotificationSettings

    settings.TENON_CLUSTER_CONFIG = deepcopy(settings.TENON_CLUSTER_CONFIG)
    settings.TENON_CLUSTER_CONFIG["control"] = {"notify": [{"module": "pushplus"}]}
    user = get_user_model().objects.create_user("notify-admin", is_staff=True)
    push = {"action": "push", "events": ["ending_soon"], "reminder_minutes": 30}
    administration.approvals(user, values={**push, "events": []})
    with pytest.raises(ValidationError):
        administration.approvals(user, values=push)
    with pytest.raises(ValidationError):
        administration.approvals(user, values={**push, "recipients": {"pushplus": {"token": "invalid"}}})
    assert not NotificationSettings.load().enabled

    token = "0123456789abcdef" * 2
    administration.approvals(user, values={**push, "recipients": {"pushplus": {"token": token}}})
    configuration = NotificationSettings.load()
    ciphertext = configuration.receivers["pushplus"]["token"]
    assert configuration.enabled and token not in ciphertext
    administration.approvals(user, values={**push, "reminder_minutes": 45})
    configuration.refresh_from_db()
    assert configuration.receivers["pushplus"]["token"] == ciphertext and configuration.reminder_minutes == 45
    administration.approvals(user, values={**push, "events": []})
    configuration.refresh_from_db()
    assert not configuration.enabled and configuration.events == []
    assert configuration.receivers["pushplus"]["token"] == ciphertext


@pytest.mark.parametrize(("device_label", "accelerator_key", "unit", "group", "quantity"), [
    ("GPU", "gpu_compute", "percent", "gpu", 100),
    ("NPU", "npu_count", "count", None, 2),
])
def test_timeline_groups_accelerator_allocations_and_host_task_resources(
    device_label, accelerator_key, unit, group, quantity, monkeypatch,
):
    from datetime import datetime, timedelta
    from django.utils import timezone
    from tenon_control.core.nodes.models import SystemObservation

    now = timezone.make_aware(datetime(2026, 1, 15, 12))
    monkeypatch.setattr(timezone, "now", lambda: now)
    owner = get_user_model().objects.create_user("timeline-owner")
    node = ComputeNode.objects.create(name="main", capabilities={"modules": [{
        "slot": "gpu", "resources": [{"key": accelerator_key, "unit": unit}],
        "texts": {"gpu.device_label": {"en": device_label}},
    }]})
    SystemObservation.objects.create(node=node, name="gpu_inventory",
        data={"devices": [{"uuid": "device-0", "index": 0}, {"uuid": "device-1", "index": 1}]})
    for key, resource_unit, allocation_group in [
        ("cpu", "cores", None), ("memory", "GiB", None), ("system_storage", "GiB", None),
        (accelerator_key, unit, group),
    ]:
        resource = RegisteredResource.objects.create(
            key=key, unit=resource_unit, label={"en": key}, allocation_group=allocation_group,
        )
        NodeResource.objects.create(node=node, resource=resource, total=100)
    image = ImageArtifact.objects.create(node=node, reference="fixture:latest")
    request_fields = {
        "user": owner, "node": node, "image": image,
        "resource_quantities": {"cpu": 2, "memory": 4, "system_storage": 5, accelerator_key: quantity},
        "resource_allocations": {"gpu": [{"gpu_compute": 50, "gpu_memory": 2}] * 2} if group else {},
    }
    task = ResourceRequest.objects.create(**request_fields, mode="batch", status="running")
    allocated_devices = ["device-1", "device-outside-inventory"]
    Workspace.objects.create(request=task, started_at=now - timedelta(hours=1), allocations={
        "gpu": [{"device_id": device, "compute_percent": 50, "memory_gib": 2} for device in allocated_devices],
    })
    booking = ResourceRequest.objects.create(**request_fields, mode="interactive", status="scheduled",
        starts_at=now + timedelta(hours=1), ends_at=now + timedelta(hours=2))
    Workspace.objects.create(request=booking)

    client = Client()
    client.force_login(owner)
    response = client.get("/api/v1/timeline")
    assert response.status_code == 200
    result = response.json()["data"]
    resource_amounts = {f"{node.pk}:cpu": "2 cores", f"{node.pk}:memory": "4 GiB", f"{node.pk}:system_storage": "5 GiB"}
    reservation_row = f"reservations-{node.pk}"
    assert {row["id"]: row["kind"] for row in result["rows"]} == {
        "device-0": "device", "device-1": "device", "device-outside-inventory": "device",
        **dict.fromkeys(resource_amounts, "resource"), reservation_row: "reservation",
    }
    assert sorted(block["row"] for block in result["blocks"] if block["id"] == str(task.pk)) == sorted([
        *allocated_devices, *resource_amounts,
    ])
    booking_blocks = [block for block in result["blocks"] if block["id"] == str(booking.pk)]
    assert [block["row"] for block in booking_blocks] == [reservation_row]
    assert set(booking_blocks[0]["amount"].split("  ")) == set(resource_amounts.values())
    group_result, = result["groups"]
    assert group_result["rows"] == result["rows"]
    assert {entry["id"] for entry in group_result["entries"]} == {str(task.pk), str(booking.pk)}
    for entry in group_result["entries"]:
        assert entry["gpu"] == len(allocated_devices)
        assert set(entry["amount"].split("  ")) == set(resource_amounts.values())


def test_home_and_physical_storage_are_not_duplicate_member_quotas():
    from django.core.exceptions import ValidationError
    from tenon_control.core.quotas.accounting import normalize_request
    from tenon_control.services.catalog import member_options, group_options
    user = get_user_model().objects.create_user("home-owner", is_staff=True)
    node = ComputeNode.objects.create(name="main")
    for key, kind, requestable in [("storage", None, False), ("home_storage", "home", True),
                                    ("work_storage", "work", True)]:
        resource = RegisteredResource.objects.create(key=key, unit="GiB", label={"en": key},
            accounting="volume", volume_kind=kind, requestable=requestable)
        NodeResource.objects.create(node=node, resource=resource, total=1000)
    with pytest.raises(ValidationError) as error:
        normalize_request(ResourceRequest(user=user, node=node, volume_sizes={"home":50,"work":1}))
    assert error.value.code == "resource_quota_exceeded" and error.value.params["resource"] == "work_storage"
    assert {row["key"] for row in member_options(user, user.pk)["resources"]} == {"work_storage"}
    assert {row["key"] for row in group_options(user, user.profile.group_id)["resources"]} == {"work_storage"}
    assert member_options(user, user.pk)["initial"]["home_size_gib"] == 50


@pytest.mark.parametrize("kind", [None, "home"])
def test_physical_capacity_cannot_be_used_as_a_member_policy(kind):
    from django.core.exceptions import ValidationError
    from tenon_control.services.commands import normalized_policy
    RegisteredResource.objects.create(key="capacity", unit="GiB", label={"en": "Capacity"},
        accounting="volume", requestable=False, volume_kind=kind)
    with pytest.raises(ValidationError):
        normalized_policy({"resource_limits": {"capacity": 100}}, {})


@pytest.mark.parametrize(("create_field", "update_field"), [
    ("home_quota_gib", "home_size_gib"), ("home_size_gib", "home_quota_gib"),
])
def test_group_home_default_is_inherited_and_members_can_override_it(create_field, update_field):
    from tenon_control.core.accounts.models import UserGroup
    from tenon_control.services.commands import save_member
    from tenon_control.services.catalog import member_options
    actor = get_user_model().objects.create_user("group-owner", is_staff=True, is_superuser=True)
    client = Client()
    client.force_login(actor)
    url = "/api/v1/admin/groups"
    created = client.post(url, {"name": "research", "make_default": True, create_field: 120},
                          content_type="application/json")
    assert created.status_code == 201
    group = UserGroup.objects.get(pk=created.json()["data"]["id"])
    assert group.home_size_gib == 120
    automatic = get_user_model().objects.create_user("automatic-owner")
    assert automatic.profile.home_size_gib == 120
    options = member_options(actor)
    assert options["initial"]["home_size_gib"] == 120
    assert options["group_defaults"][str(group.pk)]["home_size_gib"] == 120
    values = {"username": "managed-owner", "password": "Fixture-pass-3187", "group": group.pk}
    member = save_member(actor, values)
    user = get_user_model().objects.get(pk=member["id"])
    assert user.profile.home_size_gib == 120
    save_member(actor, {"group": group.pk, "home_size_gib": 160}, user.pk)
    user.profile.refresh_from_db()
    assert user.profile.home_size_gib == 160
    updated = client.patch(f"{url}/{group.pk}", {update_field: 200}, content_type="application/json")
    assert updated.status_code == 200 and updated.json()["data"]["home_size_gib"] == 200
    group.refresh_from_db()
    user.profile.refresh_from_db()
    automatic.profile.refresh_from_db()
    assert group.home_size_gib == 200
    assert user.profile.home_size_gib == 160 and automatic.profile.home_size_gib == 120


@pytest.mark.parametrize("size", [0, -1])
def test_group_home_default_requires_positive_capacity(size):
    from django.core.exceptions import ValidationError
    from tenon_control.core.accounts.models import UserGroup
    from tenon_control.services.commands import save_group
    actor = get_user_model().objects.create_user("group-owner", is_staff=True)
    group = UserGroup.objects.create(name="research")
    with pytest.raises(ValidationError):
        save_group(actor, {"home_size_gib": size}, group.pk)
    group.refresh_from_db()
    assert group.home_size_gib == 50


def test_unlimited_compute_keeps_work_and_image_capacity_limits():
    from django.core.exceptions import ValidationError
    from tenon_control.services.commands import save_group
    from tenon_control.core.quotas.accounting import normalize_request, check_image_quota
    actor = get_user_model().objects.create_user("capacity-admin", is_staff=True)
    node = ComputeNode.objects.create(name="main")
    for key, accounting, kind in [("cpu", "task", None), ("work_storage", "volume", "work"),
                                   ("image_storage", "image", None)]:
        resource = RegisteredResource.objects.create(key=key, unit="GiB", label={"en": key},
            accounting=accounting, volume_kind=kind)
        NodeResource.objects.create(node=node, resource=resource, total=1000)
    save_group(actor, {"unlimited": True, "resource_limits": {"cpu": 8, "work_storage": 20, "image_storage": 5}},
               actor.profile.group_id)
    assert ResourceQuota.objects.get(group_id=actor.profile.group_id, resource_id="cpu").limit is None
    assert ResourceQuota.objects.get(group_id=actor.profile.group_id, resource_id="work_storage").limit == 20
    task = ResourceRequest(user=actor, node=node, volume_sizes={"home":50,"work":20})
    normalize_request(task)
    check_image_quota(actor, node, 5)
    task.volume_sizes["work"] = 21
    with pytest.raises(ValidationError):
        normalize_request(task)
    with pytest.raises(ValidationError):
        check_image_quota(actor, node, 6)
    actor.profile.resource_limits = {"unlimited": True, "resources": {"work_storage": None}}
    actor.profile.save(update_fields=["resource_limits"])
    task.volume_sizes["work"] = 1
    with pytest.raises(ValidationError):
        normalize_request(task)


def test_member_system_storage_inherits_group_and_supports_individual_override():
    from decimal import Decimal
    from django.core.exceptions import ValidationError
    from tenon_control.core.policies import effective_policy
    from tenon_control.services.catalog import member_options
    from tenon_control.services.commands import save_group, save_member

    actor = get_user_model().objects.create_user("sys-admin", is_staff=True, is_superuser=True)
    member = get_user_model().objects.create_user("sys-member")
    node = ComputeNode.objects.create(name="main")
    resource = RegisteredResource.objects.create(
        key="system_storage", unit="GiB", label={"en": "System volume"}, accounting="task", integral=True,
    )
    NodeResource.objects.create(node=node, resource=resource, total=100)

    save_group(actor, {"resource_limits": {"system_storage": 8}}, member.profile.group_id)
    assert effective_policy(member).resources["system_storage"] == Decimal(8)

    options = member_options(actor, member.pk)
    assert any(item["key"] == "system_storage" for item in options["resources"])
    assert Decimal(options["initial"]["resource_limits"]["system_storage"]) == Decimal(8)

    save_member(actor, {"group": member.profile.group_id, "unlimited": True, "resource_limits": {"system_storage": 20}}, member.pk)
    assert effective_policy(member).resources["system_storage"] == Decimal(20)

    with pytest.raises(ValidationError):
        save_member(actor, {"group": member.profile.group_id, "resource_limits": {"system_storage": None}}, member.pk)
    with pytest.raises(ValidationError):
        save_member(actor, {"group": member.profile.group_id, "resource_limits": {"system_storage": 12.5}}, member.pk)
