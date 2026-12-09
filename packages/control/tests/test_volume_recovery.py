from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from tenon_contracts.handoffs import LoginAddress, Volume
from tenon_contracts.messages import Operation, TaskStatus
from tenon_contracts.texts import Message
from tenon_control.core.accounts.models import SSHKey
from tenon_control.core.audit.models import AuditLog
from tenon_control.core.events.models import Notification
from tenon_control.core.nodes.models import ComputeNode, StoragePool, SystemObservation
from tenon_control.core.quotas.accounting import persistent_usage
from tenon_control.core.quotas.models import NodeResource, RegisteredResource, ResourceReservation
from tenon_control.core.requests.models import ResourceRequest
from tenon_control.core.retention.models import ImageArtifact, VolumeAllocation
from tenon_control.core.tasks.models import Workspace
from tenon_control.core.volumes import request_volume_deletion
from tenon_control.loop.links import Links
from tenon_control.loop.reconcile import Reconciler
from tenon_control.loop.storage import sync_storage
from tenon_control.slots.gateway import NodeCommandError

pytestmark = pytest.mark.django_db
GIB = 2**30


@pytest.fixture
def retained_volume(settings):
    settings.TENON_CLUSTER_CONFIG = {
        "control": {"notify": [{"module": "inapp"}]},
        "hosts": {"main": {"roles": ["control", "node"]}},
    }
    member = get_user_model().objects.create_user("worker")
    admin = get_user_model().objects.create_user("operator", is_staff=True)
    now = timezone.now()
    node = ComputeNode.objects.create(name="main", state="online", last_seen=now)
    pool = StoragePool.objects.create(
        node=node, name="data", capacity_gib=100, free_gib=80, reserved_gib=20,
        healthy=True, observed_at=now,
    )
    for key, total, unit in [("cpu", 8, "cores"), ("memory", 16, "GiB"), ("system_storage", 100, "GiB")]:
        definition = RegisteredResource.objects.create(key=key, unit=unit, integral=True, minimum=1)
        NodeResource.objects.create(node=node, resource=definition, total=total)
    work_definition = RegisteredResource.objects.create(
        key="work_storage", unit="GiB", accounting="volume", volume_kind="work", requestable=False,
    )
    NodeResource.objects.create(node=node, resource=work_definition, total=100)
    SystemObservation.objects.create(node=node, name="system_disk", data={
        "capacity_bytes": 100 * GIB, "free_bytes": 100 * GIB, "used_bytes": 0,
        "available_bytes": 100 * GIB, "healthy": True, "observed_at": now.isoformat(),
    })
    image = ImageArtifact.objects.create(
        node=node, owner=member, name="original", reference="example.test/original:1",
        node_image_id="original", architecture=node.architecture, verified=True,
    )
    original = ResourceRequest.objects.create(
        node=node, user=member, image=image, mode="interactive", status="failed", purpose="original",
        starts_at=now - timedelta(hours=2), ends_at=now - timedelta(hours=1),
    )
    Workspace.objects.create(request=original, started_at=original.starts_at, ended_at=original.ends_at,
                             cleanup_complete=True)
    volume = VolumeAllocation(
        node=node, user=member, request=original, pool=pool, kind="work", state="bound",
        size_gib=20, location="retained-workspace", retain_until=now + timedelta(hours=1), notified_at=now,
    )
    volume.handoff = Volume(
        id=str(volume.pk), node_id=node.name, owner=str(member.pk), form="test-volume",
        location=volume.location, size_gib=volume.size_gib,
    ).model_dump(mode="json")
    volume.save()
    client = Client()
    client.force_login(admin)
    return SimpleNamespace(
        member=member, admin=admin, client=client, node=node, pool=pool, volume=volume,
        original=original, work_definition=work_definition, url=f"/api/v1/volumes/{volume.pk}/recover",
    )


def recover(case, data=None, **headers):
    return case.client.post(case.url, data={} if data is None else data, content_type="application/json", **headers)


def listed_volume(case):
    response = case.client.get("/api/v1/admin/storage")
    assert response.status_code == 200
    return next(row for row in response.json()["data"]["volumes"]["items"] if row["id"] == str(case.volume.pk))


@pytest.mark.parametrize("reuse_home", [False, True])
def test_recovery_binds_the_same_work_volume_within_real_capacity(retained_volume, reuse_home):
    case = retained_volume
    if reuse_home:
        home = VolumeAllocation.objects.create(
            node=case.node, user=case.member, pool=case.pool, kind="home", state="bound", size_gib=30,
        )
        case.pool.reserved_gib += 30
        case.pool.save(update_fields=["reserved_gib"])
    VolumeAllocation.objects.filter(pk=case.volume.pk).update(retain_until=timezone.now() - timedelta(seconds=1))
    assert listed_volume(case)["can_recover"] is True
    response = recover(case, {"duration_hours": 7}, HTTP_IDEMPOTENCY_KEY="recover")
    assert response.status_code == 201
    data = response.json()["data"]
    repeated = recover(case, {"duration_hours": 7}, HTTP_IDEMPOTENCY_KEY="recover")
    assert repeated.status_code == 201
    assert repeated.json()["data"]["id"] == data["id"]
    assert repeated.headers["Idempotency-Replayed"] == "true"
    task = ResourceRequest.objects.get(pk=data["id"])
    assert (task.user, task.node, task.image) == (case.member, case.node, case.original.image)
    assert (task.mode, task.status, task.reviewed_by, task.review_reason) == (
        "interactive", "approved", case.admin, "volume_recovery",
    )
    assert task.ends_at - task.starts_at == timedelta(hours=7)
    assert task.source_environment_id is None
    assert data["volume"]["id"] == str(case.volume.pk)
    assert data["gpu"] == 0 and data["cpu"] == 2 and data["memory_gib"] == 4
    assert dict(ResourceReservation.objects.filter(subject=data["id"]).values_list("resource_id", "amount")) == {
        "cpu": 2, "memory": 4, "system_storage": 5,
    }
    request_volume_deletion(case.volume.pk, None)
    case.volume.refresh_from_db()
    case.original.refresh_from_db()
    assert case.volume.request_id == task.pk
    assert case.volume.state == "bound"
    assert case.volume.retain_until is None and case.volume.notified_at is None
    assert case.original.status == "failed"
    assert case.original.workspace.cleanup_complete
    assert VolumeAllocation.objects.filter(kind="work").count() == 1
    assert persistent_usage(case.member, case.node, case.work_definition) == 20
    current_home = VolumeAllocation.objects.get(user=case.member, node=case.node, kind="home")
    if reuse_home:
        assert current_home.pk == home.pk
    else:
        assert current_home.state == "reserved"
    assert task.volume_sizes == {"home": current_home.size_gib, "work": 20}
    case.pool.refresh_from_db()
    assert case.pool.reserved_gib == 20 + current_home.size_gib
    row = AuditLog.objects.get(action="volume_recovered", target=data["id"])
    assert row.actor == case.admin
    assert row.detail["source"] == str(case.original.pk) and row.detail["work_volume_id"] == str(case.volume.pk)
    notification = Notification.objects.get(event="volume_recovered")
    assert notification.recipient == case.member and notification.payload["parameters"]["target"] == data["id"]
    assert listed_volume(case)["can_recover"] is False
    assert recover(case).json()["error"]["code"] == "volume_in_use"
    assert ResourceRequest.objects.count() == 2


def test_recovery_authorization_and_duration_contract(retained_volume):
    case = retained_volume
    assert Client().post(case.url).status_code == 401
    member = Client()
    member.force_login(case.member)
    assert member.post(case.url).status_code == 403
    assert member.get("/api/v1/admin/storage").status_code == 403
    for duration in (0, 25, True, 1.5, "4", None):
        response = recover(case, {"duration_hours": duration})
        assert response.status_code == 400
        assert "duration_hours" in response.json()["error"]["fields"]
    assert ResourceRequest.objects.count() == 1


@pytest.mark.parametrize(("blocker", "code"), [
    ("busy", "volume_in_use"),
    ("handoff", "volume_not_recoverable"),
    ("delete", "volume_not_recoverable"),
    ("offline", "node_unavailable"),
    ("image", "recovery_image_unavailable"),
    ("home_delete", "recovery_home_unavailable"),
    ("home_capacity", "recovery_home_capacity_unavailable"),
    ("cpu_capacity", "node_capacity_exceeded"),
    ("system_capacity", "node_capacity_exceeded"),
])
def test_recovery_rejects_ineligible_volumes_atomically(retained_volume, blocker, code):
    case = retained_volume
    if blocker == "busy":
        Workspace.objects.filter(request=case.original).update(cleanup_complete=False)
    elif blocker == "handoff":
        VolumeAllocation.objects.filter(pk=case.volume.pk).update(handoff={"id": str(case.volume.pk)})
    elif blocker == "delete":
        request_volume_deletion(case.volume.pk, case.admin)
    elif blocker == "offline":
        ComputeNode.objects.filter(pk=case.node.pk).update(state="offline")
    elif blocker == "image":
        ImageArtifact.objects.filter(pk=case.original.image_id).update(state="deleting")
    elif blocker == "home_delete":
        VolumeAllocation.objects.create(node=case.node, user=case.member, pool=case.pool,
                                        kind="home", state="deleting", size_gib=30)
    elif blocker == "home_capacity":
        StoragePool.objects.filter(pk=case.pool.pk).update(free_gib=0)
    elif blocker == "cpu_capacity":
        NodeResource.objects.filter(node=case.node, resource_id="cpu").update(used=7)
    elif blocker == "system_capacity":
        disk = SystemObservation.objects.get(node=case.node, name="system_disk")
        disk.data["available_bytes"] = 4 * GIB
        disk.save(update_fields=["data"])

    assert listed_volume(case)["can_recover"] is False
    response = recover(case)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == code
    case.volume.refresh_from_db()
    case.pool.refresh_from_db()
    assert case.volume.request_id == case.original.pk
    assert case.volume.retain_until and case.volume.notified_at
    assert ResourceRequest.objects.count() == 1
    assert case.pool.reserved_gib == 20
    assert not ResourceReservation.objects.exists()
    assert not AuditLog.objects.filter(action="volume_recovered").exists()


def test_recovery_falls_back_to_a_ready_shared_image_on_the_volume_node(retained_volume):
    case = retained_volume
    ImageArtifact.objects.filter(pk=case.original.image_id).update(state="deleted")
    shared = ImageArtifact.objects.create(
        node=case.node, name="shared", reference="example.test/shared:1", architecture=case.node.architecture,
        shared=True, verified=True,
    )
    response = case.client.post(case.url, data="", content_type="application/json")
    assert response.status_code == 201
    task = ResourceRequest.objects.get(pk=response.json()["data"]["id"])
    assert task.image_id == shared.pk
    assert task.ends_at - task.starts_at == timedelta(hours=4)


def test_recovery_waits_for_unbound_collection_to_confirm_retained_storage(retained_volume):
    case = retained_volume
    Workspace.objects.filter(request=case.original).update(started_at=None)
    gateway = Mock()
    gateway.request.side_effect = [NodeCommandError(Message(code="operation.pending")), {"discarded": False}]
    sync_storage(gateway, case.node)
    assert listed_volume(case)["can_recover"] is False
    assert recover(case).json()["error"]["code"] == "volume_discard_pending"
    sync_storage(gateway, case.node)
    assert listed_volume(case)["can_recover"] is True
    assert recover(case).status_code == 201
    assert [call.args[1] for call in gateway.request.call_args_list] == [Operation.STORAGE_DISCARD_UNBOUND] * 2


@pytest.mark.parametrize("stop", [False, True], ids=["expiry", "owner-stop"])
def test_recovery_dispatch_ssh_and_retention(retained_volume, stop, django_capture_on_commit_callbacks):
    case = retained_volume
    another = ResourceRequest.objects.create(
        node=case.node, user=case.member, image=case.original.image, mode="batch", status="running",
        purpose="active",
    )
    Workspace.objects.create(request=another, dispatch_started_at=timezone.now())
    case.member.profile.resource_limits = {
        "concurrent_tasks": 1, "resources": {"cpu": "2", "memory": "4", "work_storage": "0"},
    }
    case.member.profile.save(update_fields=["resource_limits"])
    for key, amount in {"cpu": 2, "memory": 4, "system_storage": 5}.items():
        ResourceReservation.objects.create(
            owner=case.member, node=case.node, subject=str(another.pk), resource_id=key, amount=amount,
        )
    for user, key in [(case.member, "worker-key"), (case.admin, "operator-key")]:
        SSHKey.objects.create(user=user, name="access", public_key=key, fingerprint=key)
    response = recover(case)
    assert response.status_code == 201
    task = ResourceRequest.objects.get(pk=response.json()["data"]["id"])
    home = VolumeAllocation.objects.get(node=case.node, user=case.member, kind="home")
    now = timezone.now()
    feasible = False

    def run_on_node(node, operation, **payload):
        if operation == Operation.STORAGE_PREPARE:
            return {"location": "new-home", "size_gib": payload["request"]["size_gib"]}
        if operation == Operation.RESOURCE_ASSESS:
            return {"feasible": feasible, "quantities": payload["resources"], "gpus": payload["gpus"]}
        if operation == Operation.TASK_START:
            return TaskStatus(id=payload["id"], state="running", port=payload["login_port"]).model_dump(mode="json")
        if operation == Operation.TASK_STOP:
            return TaskStatus(id=payload["task_id"], state="ended", ended_at=now).model_dump(mode="json")
        assert operation in {Operation.TASK_ACK, Operation.STORAGE_DELETE}
        return {}

    entry = SimpleNamespace(
        requires_public_port=True,
        open=lambda key, username, forward, port: LoginAddress(
            task_id=key, username=username, host="example.test", port=port,
        ),
        close=Mock(),
    )
    transport = SimpleNamespace(open_port=lambda endpoint, port: nullcontext())
    gateway = Mock()
    gateway.request.side_effect = run_on_node
    gateway.module.side_effect = lambda node, slot: entry if slot == "entry" else transport
    reconciler = Reconciler(case.node, gateway, clock=lambda: now)
    sync_storage(gateway, case.node)
    reconciler.dispatch(task)
    task.refresh_from_db()
    assert task.status == "approved"
    assert ResourceReservation.objects.filter(subject=str(task.pk)).count() == 3
    feasible = True
    reconciler.dispatch(task)
    task.refresh_from_db()
    assert task.status == "running"
    payload = task.workspace.dispatch_payload
    assert not payload["gpus"]
    assert payload["identity"]["ssh_keys"] == ["worker-key", "operator-key"]
    assert {volume["mount_path"]: volume["id"] for volume in payload["volumes"]} == {
        "/workspace": str(case.volume.pk), "/home/worker": str(home.pk),
    }
    assert all(call.args[1] != Operation.STORAGE_COPY for call in gateway.request.call_args_list)
    links = Links(gateway)
    links.tick()
    owner = Client()
    owner.force_login(case.member)
    url = f"/api/v1/tasks/{task.pk}/connection"
    owner_connection = owner.get(url).json()["data"]["connection"]
    admin_connection = case.client.get(url).json()["data"]
    assert owner_connection and owner_connection == admin_connection["connection"]
    assert admin_connection["administrator_access"]["ready"] is True
    if stop:
        assert owner.post(
            f"/api/v1/tasks/{task.pk}/stop", data={}, content_type="application/json",
        ).status_code == 202
    else:
        now = task.ends_at + timedelta(seconds=1)
    with django_capture_on_commit_callbacks(execute=True):
        reconciler.dispatch(task)
    links.tick()
    task.refresh_from_db()
    case.volume.refresh_from_db()
    assert task.status == ("canceled" if stop else "expired")
    assert task.workspace.cleanup_complete and not task.workspace.connection
    assert not ResourceReservation.objects.filter(subject=str(task.pk)).exists()
    assert ResourceReservation.objects.filter(subject=str(another.pk)).count() == 3
    assert case.volume.retain_until > timezone.now()
    request_volume_deletion(case.volume.pk, None)
    case.volume.refresh_from_db()
    assert case.volume.state == "bound"
    VolumeAllocation.objects.filter(pk=case.volume.pk).update(retain_until=timezone.now() - timedelta(seconds=1))
    sync_storage(gateway, case.node)
    sync_storage(gateway, case.node)
    case.volume.refresh_from_db()
    case.pool.refresh_from_db()
    case.original.refresh_from_db()
    assert case.volume.state == "deleted"
    assert case.pool.reserved_gib == home.size_gib
    assert case.original.status == "failed"
    assert persistent_usage(case.member, case.node, case.work_definition) == 0
