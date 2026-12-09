from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client
from django.utils import timezone

from tenon_contracts.handoffs import Volume
from tenon_contracts.messages import CapabilityReport, Operation
from tenon_contracts.resources import ResourceUsage, StoragePoolUsage
from tenon_contracts.texts import Message
from tenon_control.core.audit.models import AuditLog
from tenon_control.core.nodes.models import ComputeNode, StoragePool
from tenon_control.core.requests.models import ResourceRequest
from tenon_control.core.retention.models import EnvironmentSnapshot, ImageArtifact, VolumeAllocation
from tenon_control.core.services import approve, pool_available
from tenon_control.core.tasks.models import Workspace
from tenon_control.core.volumes import DISCARD_PENDING, collect_unbound_volumes
from tenon_control.loop.reconcile import Reconciler
from tenon_control.loop.storage import sync_storage
from tenon_control.services.resources import register_capabilities
from tenon_control.slots.gateway import NodeCommandError

pytestmark = pytest.mark.django_db
API = "/api/v1/"


@pytest.fixture
def home_volume():
    users = get_user_model()
    owner, admin = users.objects.create_user("worker"), users.objects.create_user("operator", is_staff=True)
    node = ComputeNode.objects.create(name="main", state="online", last_seen=timezone.now())
    pool = StoragePool.objects.create(node=node, name="data", capacity_gib=300, free_gib=180,
                                     reserved_gib=80, observed_at=timezone.now(), healthy=True, buffer_percent=0)
    home = VolumeAllocation(node=node, pool=pool, user=owner, kind="home", state="bound", size_gib=80,
                            location="home-claim")
    home.handoff = Volume(id=str(home.pk), node_id=node.name, owner=str(owner.pk), size_gib=80,
                          location=home.location, mount_path="/home/worker", form="test-volume",
                          metadata={"storage_class": "source-class"}).model_dump(mode="json")
    home.save()
    client = Client()
    client.force_login(admin)
    return SimpleNamespace(owner=owner, admin=admin, node=node, pool=pool, home=home, client=client,
                           url=f"{API}volumes/{home.pk}")


def resize(case, size, **headers):
    return case.client.post(case.url + "/resize", {"size_gib": size}, content_type="application/json", **headers)


def listed_home(case, **headers):
    rows = case.client.get(API + "admin/storage", **headers).json()["data"]["volumes"]["items"]
    return next(row for row in rows if row["id"] == str(case.home.pk))


def task_for(case, state):
    image = ImageArtifact.objects.create(node=case.node, owner=case.owner, verified=True,
                                         architecture=case.node.architecture, reference="registry.test/base")
    return ResourceRequest.objects.create(
        node=case.node, user=case.owner, image=image, status=state, mode="interactive",
        starts_at=timezone.now() - timedelta(minutes=1), ends_at=timezone.now() + timedelta(hours=1),
        volume_sizes={"home": 80, "work": 20},
    )


def test_expand_running_home_reserves_delta_and_publishes_confirmed_capacity(home_volume):
    case = home_volume
    task_for(case, "running")
    assert listed_home(case)["can_resize"] is True
    response = resize(case, 110, HTTP_IDEMPOTENCY_KEY="expand")
    assert response.status_code == 202
    data = response.json()["data"]
    assert (data["state"], data["size_gib"], data["resize_target_gib"], data["busy"]) == ("resizing", 80, 110, True)
    assert data["can_resize"] is False and data["resize_error"] is None
    case.pool.refresh_from_db()
    assert case.pool.reserved_gib == 110
    assert pool_available(case.pool) == 150

    gateway = Mock()
    gateway.request.side_effect = [
        NodeCommandError(Message(code="operation.pending")),
        {**case.home.handoff, "size_gib": "110"},
    ]
    sync_storage(gateway, case.node)
    assert listed_home(case)["state"] == "resizing"
    sync_storage(gateway, case.node)
    data = listed_home(case)
    assert (data["state"], data["size_gib"], data["resize_target_gib"], data["pool_id"]) == (
        "bound", 110, None, case.pool.pk,
    )
    assert data["resize_error"] is None
    case.pool.refresh_from_db()
    assert case.pool.reserved_gib == 110
    assert AuditLog.objects.filter(action="volume_resized", target=case.home.pk).count() == 1

    replay = resize(case, 110, HTTP_IDEMPOTENCY_KEY="expand")
    assert replay.status_code == 202 and replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json()["data"] == response.json()["data"]
    assert resize(case, 120, HTTP_IDEMPOTENCY_KEY="expand").status_code == 409
    assert AuditLog.objects.filter(action="volume_resize_requested", target=case.home.pk).count() == 1


def test_shrink_reserves_destination_through_pool_reports_and_switches_attachment(home_volume):
    case = home_volume
    destination = StoragePool.objects.create(
        node=case.node, name="destination", capacity_gib=300, free_gib=300, reserved_gib=0,
        observed_at=timezone.now(), healthy=True, buffer_percent=0,
    )
    assert resize(case, 50).status_code == 202
    case.pool.refresh_from_db()
    destination.refresh_from_db()
    assert (case.pool.reserved_gib, destination.reserved_gib) == (80, 50)
    for reported in (0, 50):
        register_capabilities(case.node.pk, CapabilityReport(
            node_id=case.node.name, architecture=case.node.architecture, resources=ResourceUsage(pools=[
                StoragePoolUsage(name=case.pool.name, capacity_gib=300, free_gib=180, reserved_gib=80,
                                 metadata={"storage_class": "source-class"}),
                StoragePoolUsage(name=destination.name, capacity_gib=300, free_gib=300 - reported,
                                 reserved_gib=reported, metadata={"storage_class": "target-class"}),
            ]),
        ))
        destination.refresh_from_db()
        assert destination.reserved_gib == 50

    gateway = Mock()
    gateway.request.return_value = {**case.home.handoff, "size_gib": "50", "location": "replacement",
                                    "metadata": {"storage_class": "target-class"}}
    sync_storage(gateway, case.node)
    gateway.request.assert_called_once()
    assert gateway.request.call_args.args[1] == Operation.STORAGE_RESIZE
    assert gateway.request.call_args.kwargs["pool"] == "destination"
    case.home.refresh_from_db()
    case.pool.refresh_from_db()
    destination.refresh_from_db()
    assert (case.home.pool_id, case.home.size_gib, case.home.location, case.home.state) == (
        destination.pk, 50, "replacement", "bound",
    )
    assert (case.pool.reserved_gib, destination.reserved_gib) == (0, 50)


@pytest.mark.parametrize("target,code", [
    (50, "storage.resize_insufficient_space"), (50, "storage.copy_failed"),
    (50, "storage.capacity_unavailable"), (110, "command.failed"),
])
def test_terminal_resize_failure_releases_reservation_and_preserves_attachment(home_volume, target, code):
    case = home_volume
    original = case.home.handoff
    assert resize(case, target).status_code == 202
    case.pool.refresh_from_db()
    assert case.pool.reserved_gib == (130 if target == 50 else 110)
    gateway = Mock()
    gateway.request.side_effect = NodeCommandError(Message(code=code))
    sync_storage(gateway, case.node)
    sync_storage(gateway, case.node)
    gateway.request.assert_called_once()
    case.home.refresh_from_db()
    case.pool.refresh_from_db()
    assert (case.home.handoff, case.home.location, case.home.size_gib, case.home.state) == (
        original, "home-claim", 80, "bound",
    )
    assert case.pool.reserved_gib == 80
    data = listed_home(case)
    assert data["resize_error"]["code"] == code
    assert data["resize_target_gib"] is None and data["deletion_error"] == "" and data["can_resize"]
    assert AuditLog.objects.get(action="volume_resize_failed", target=case.home.pk).detail["error"]["code"] == code
    assert resize(case, 40).json()["data"]["resize_error"] is None


@pytest.mark.parametrize("activity", ["running", "submitted", "cleanup", "snapshot"])
def test_shrink_requires_idle_home_volume(home_volume, activity):
    case = home_volume
    task = task_for(case, activity if activity in {"running", "submitted"} else "failed")
    if activity == "cleanup":
        Workspace.objects.create(request=task, cleanup_complete=False)
    if activity == "snapshot":
        EnvironmentSnapshot.objects.create(source=task, status="working")
    result = resize(case, 50)
    assert result.status_code == 400
    assert result.json()["error"]["code"] == "volume_resize_in_use"


@pytest.mark.parametrize(
    "target,changes,code",
    [
        (81, {"free_gib": 0}, "volume_resize_capacity_unavailable"),
        (50, {"free_gib": 49}, "volume_resize_capacity_unavailable"),
        (100, {"healthy": False}, "volume_resize_pool_unavailable"),
        (100, {"observed_at": None}, "volume_resize_pool_unavailable"),
        (50, {"observed_at": None}, "volume_resize_capacity_unavailable"),
        (80, {}, "volume_resize_same_size"),
    ],
)
def test_resize_checks_current_capacity_and_pool_health(home_volume, target, changes, code):
    case = home_volume
    StoragePool.objects.filter(pk=case.pool.pk).update(**changes)
    result = resize(case, target)
    assert result.status_code == 400
    assert result.json()["error"]["code"] == code
    assert listed_home(case)["state"] == "bound"


@pytest.mark.parametrize("changes,code", [
    ({"kind": "work"}, "volume_not_resizable"),
    ({"state": "reserved"}, "volume_not_resizable"),
    ({"state": "deleting"}, "volume_not_resizable"),
    ({"handoff": {}}, "volume_not_resizable"),
    ({"deletion_error": DISCARD_PENDING}, DISCARD_PENDING),
])
def test_resize_rejects_ineligible_attachments(home_volume, changes, code):
    case = home_volume
    VolumeAllocation.objects.filter(pk=case.home.pk).update(**changes)
    assert listed_home(case)["can_resize"] is False
    result = resize(case, 50)
    assert result.status_code == 400
    assert result.json()["error"]["code"] == code


def test_resize_excludes_approval_dispatch_recovery_deletion_and_discard(home_volume):
    case = home_volume
    assert resize(case, 50).status_code == 202
    gateway = Mock()
    collect_unbound_volumes(gateway, case.node)
    gateway.request.assert_not_called()
    assert resize(case, 40).json()["error"]["code"] == "volume_resize_pending"
    assert case.client.delete(case.url).json()["error"]["code"] == "volume_resize_pending"

    task = task_for(case, "submitted")
    client = Client()
    client.force_login(case.owner)
    result = client.post(API + "tasks", {"node": case.node.pk, "purpose": "analysis", "image": task.image_id},
                         content_type="application/json")
    assert result.status_code == 400
    assert result.json()["error"]["code"] == "volume_resize_pending"
    with pytest.raises(ValidationError) as error:
        approve(task.pk, case.admin)
    assert error.value.code == "volume_resize_pending"
    task.status = "approved"
    task.save(update_fields=["status"])
    Workspace.objects.create(request=task)
    Reconciler(case.node, gateway).dispatch(task)
    gateway.request.assert_not_called()
    task.status = "failed"
    task.save(update_fields=["status"])
    Workspace.objects.filter(request=task).update(cleanup_complete=True)
    work = VolumeAllocation(node=case.node, user=case.owner, request=task, pool=case.pool,
                            kind="work", size_gib=20, state="bound", location="workspace")
    work.handoff = Volume(id=str(work.pk), node_id=case.node.name, owner=str(case.owner.pk), size_gib=20,
                          location=work.location, form="test-volume").model_dump(mode="json")
    work.save()
    result = case.client.post(f"{API}volumes/{work.pk}/recover", {}, content_type="application/json")
    assert result.status_code == 400
    assert result.json()["error"]["code"] == "volume_resize_pending"


def test_resize_schema_and_admin_authorization(home_volume):
    case = home_volume
    for size in (0, 1.5, True, "50"):
        result = resize(case, size)
        assert result.status_code == 400
        assert "size_gib" in result.json()["error"]["fields"]
    client = Client()
    url = case.url + "/resize"
    assert client.post(url, {"size_gib": 50}, content_type="application/json").status_code == 401
    client.force_login(case.owner)
    assert client.post(url, {"size_gib": 50}, content_type="application/json").status_code == 403
    schema = client.get(API + "openapi.json").json()
    endpoint = schema["paths"][API + "volumes/{pk}/resize"]["post"]
    assert "202" in endpoint["responses"]
    assert any(parameter["name"] == "Idempotency-Key" for parameter in endpoint["parameters"])
    models = schema["components"]["schemas"]
    assert models["VolumeResizeRequest"]["properties"]["size_gib"]["minimum"] == 1
    assert {"can_resize", "resize_target_gib", "resize_error"} <= models["AdminVolumeData"]["properties"].keys()
    assert API + "volumes/{pk}/usage" in schema["paths"]


def test_volume_usage_endpoint_reports_live_usage_and_degrades_when_offline(home_volume, monkeypatch):
    case = home_volume
    url = case.url + "/usage"
    anon = Client()
    assert anon.get(url).status_code == 401
    anon.force_login(case.owner)
    assert anon.get(url).status_code == 403

    used_bytes = int(215.5 * (1024 ** 3))
    cap_bytes = int(1007 * (1024 ** 3))
    gateway = Mock()
    gateway.request.return_value = {
        "used_bytes": used_bytes,
        "capacity_bytes": cap_bytes,
        "available_bytes": cap_bytes - used_bytes,
        "provisioned": True,
        "mounted": False,
    }
    monkeypatch.setattr("tenon_control.services.volume_resize.Gateway", lambda: gateway)

    res = case.client.get(url)
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["available"] is True
    assert data["provisioned"] is True
    assert data["used_bytes"] == used_bytes
    assert data["recommended_min_gib"] == 235
    gateway.request.assert_called_once_with(
        case.node, Operation.STORAGE_USAGE, volume_id=str(case.home.pk), owner=str(case.owner.pk)
    )

    case.node.state = "offline"
    case.node.save(update_fields=["state"])
    offline = case.client.get(url)
    assert offline.status_code == 200
    assert offline.json()["data"]["available"] is False
    assert offline.json()["data"]["used_bytes"] is None
