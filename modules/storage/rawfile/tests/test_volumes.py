import json
import subprocess
from types import SimpleNamespace

import pytest

from tenon_contracts.handoffs import VolumeRequest
from tenon_contracts.assessment import ResourceIntent
from tenon_contracts.module import ModuleContext, SlotError, SlotPending
from tenon_contracts.testing import StorageContract
from tenon_contracts.testing.helpers import await_result
from tenon_storage_rawfile.module import COPY_SCRIPT, Module


def test_pool_configuration_rejects_invalid_capacity_and_paths():
    valid = {"name": "data", "path": "/fixture", "storage_class": "data"}
    for change in ({"buffer_percent": 100}, {"buffer_percent": -1}, {"path": "relative"}, {"unknown": True}):
        with pytest.raises(ValueError):
            Module.validate_options({"pools": [{**valid, **change}]})


class VolumeBackend:
    def __init__(self):
        self.claims, self.jobs, self.pods = {}, {}, []
        self.persistent_volumes = {}
        self.deleted = []
        self.copy_complete = False
        self.delayed_deletion = set()

    def __call__(self, args, **kwargs):
        args = args[4:]
        result = None
        if args[:2] == ["get", "pods"]:
            result = {"items": self.pods}
        elif args[0] == "get":
            collection = {"pvc": self.claims, "pv": self.persistent_volumes, "job": self.jobs}[args[1]]
            result = collection.get(args[2])
            if args[1] == "job" and result and self.copy_complete:
                result["status"] = {"succeeded": 1}
        elif args[0] == "create":
            result = json.loads(kwargs["input"])
            result["metadata"].update(uid="uid-" + result["metadata"]["name"], resourceVersion="1")
            collection = self.claims if result["kind"] == "PersistentVolumeClaim" else self.jobs
            collection[result["metadata"]["name"]] = result
        elif args[0] == "delete":
            name = args[2].split("/")[-1]
            collection = self.jobs if "/jobs/" in args[2] else self.claims
            if name in self.delayed_deletion:
                collection[name]["metadata"]["deletionTimestamp"] = "pending"
            else:
                collection.pop(name)
                if collection is self.claims:
                    self.deleted.append(name)
        elif args[0] == "annotate":
            key, value = args[3].split("=", 1)
            self.claims[args[2]]["metadata"]["annotations"][key] = value
        elif args[0] == "patch":
            patch = json.loads(args[args.index("-p") + 1])
            self.claims[args[2]]["spec"].update(patch["spec"])
        return SimpleNamespace(stdout=json.dumps(result) if result is not None else "")


@pytest.fixture
def storage(tmp_path):
    backend = VolumeBackend()
    return Module(ModuleContext(node_id="node-a", state_directory=tmp_path), run=backend), backend


def test_creation_is_idempotent_and_owner_scoped(storage):
    module, backend = storage
    request = VolumeRequest(id="work-a", kind="work", mount_path="/workspace", size_gib=20)
    first = module.create("owner-a", request)
    assert module.create("owner-a", request) == first
    with pytest.raises(SlotError) as caught:
        module.create("owner-b", request)
    assert caught.value.message.code == "storage.volume_unavailable"
    assert len(backend.claims) == 1


def test_shrink_publishes_new_volume_after_successful_copy(storage, monkeypatch):
    module, backend = storage
    module.context.options["pools"] = [
        {"name": "source", "path": "/source", "storage_class": "source-class"},
        {"name": "destination", "path": "/destination", "storage_class": "destination-class"},
    ]
    monkeypatch.setattr("tenon_storage_rawfile.module.os.statvfs", lambda path: SimpleNamespace(
        f_blocks=200 if path == "/source" else 100, f_bavail=100 if path == "/destination" else 200, f_frsize=2**30,
    ))
    source = module.create("owner-a", VolumeRequest(id="work-a", kind="work", mount_path="/workspace", size_gib=20))
    assert source.metadata["storage_class"] == "source-class"
    with pytest.raises(SlotPending):
        module.resize(source.id, source.owner, 10, pool="destination")
    assert module.get(source.id, source.owner).location == source.location
    assert backend.deleted == []
    backend.copy_complete = True
    resized = module.resize(source.id, source.owner, 10, pool="destination")
    assert resized.size_gib == 10
    assert resized.location != source.location
    assert resized.metadata["storage_class"] == "destination-class"
    assert backend.deleted == [source.location]
    assert backend.jobs == {}
    assert module.get(source.id, source.owner) == resized


def test_busy_volume_cannot_shrink_or_delete(storage):
    module, backend = storage
    source = module.create("owner-a", VolumeRequest(id="work-a", kind="work", mount_path="/workspace", size_gib=20))
    backend.pods = [{"status": {"phase": "Running"}, "spec": {"volumes": [{"persistentVolumeClaim": {"claimName": source.location}}]}}]
    with pytest.raises(SlotPending):
        module.resize(source.id, source.owner, 10)
    with pytest.raises(SlotPending):
        module.delete(source.id, source.owner)
    assert backend.deleted == []


def test_missing_owned_claim_is_reported_without_recreation(storage):
    module, backend = storage
    request = VolumeRequest(id="work-a", kind="work", mount_path="/workspace", size_gib=20)
    module.create("owner-a", request)
    backend.claims.clear()
    with pytest.raises(FileNotFoundError):
        module.create("owner-a", request)
    assert backend.claims == {}


def test_interrupted_resize_finishes_from_durable_transition(storage, monkeypatch):
    module, backend = storage
    source = module.create("owner-a", VolumeRequest(id="work-a", kind="work", mount_path="/workspace", size_gib=20))
    with pytest.raises(SlotPending):
        module.resize(source.id, source.owner, 10)
    backend.copy_complete = True
    original = module.command

    def interrupted(*args, **kwargs):
        if args[0] == "annotate":
            raise ConnectionError()
        return original(*args, **kwargs)

    monkeypatch.setattr(module, "command", interrupted)
    with pytest.raises(SlotPending):
        module.resize(source.id, source.owner, 10)
    assert len(backend.claims) == 2
    assert backend.deleted == []
    restarted = Module(module.context, run=backend)
    resized = restarted.resize(source.id, source.owner, 10)
    assert resized.size_gib == 10
    assert len(backend.claims) == 1
    assert "resize_transition" not in resized.metadata


@pytest.mark.parametrize("exit_code,error", [
    (72, "storage.resize_insufficient_space"),
    (1, "storage.copy_failed"),
])
def test_failed_shrink_releases_job_and_temporary_storage(storage, exit_code, error):
    module, backend = storage
    request = VolumeRequest(id="home-a", kind="home", mount_path="/home/owner", size_gib=20)
    source = module.create("owner-a", request)
    args = (source.id, source.owner, 10)
    with pytest.raises(SlotPending):
        module.resize(*args, resize_id="first")
    target_id = source.id + ":resize:10"
    target = module.get(target_id, source.owner)
    name, job = next(iter(backend.jobs.items()))
    pod = {
        "status": {"phase": "Running"}, "spec": {"volumes": [
            {"persistentVolumeClaim": {"claimName": source.location}},
        ]},
    }
    backend.pods = [pod]
    with pytest.raises(SlotPending):
        module.resize(*args, resize_id="first")
    assessment = module.assess(ResourceIntent(owner=source.owner, volumes=[request]))
    assert not assessment.feasible and assessment.reason.code == "storage.resize_pending"

    job["status"] = {"failed": 1}
    pod["status"] = {"phase": "Failed", "containerStatuses": [
        {"name": "copy", "state": {"terminated": {"exitCode": exit_code}}},
    ]}
    backend.delayed_deletion.add(name)
    with pytest.raises(SlotPending):
        module.resize(*args, resize_id="first")
    assert target.location in backend.claims

    backend.jobs.clear()
    backend.pods.clear()
    backend.delayed_deletion.add(target.location)
    restarted = Module(module.context, run=backend)
    with pytest.raises(SlotPending):
        restarted.resize(*args, resize_id="first")
    assert module.path(target_id).exists()

    backend.claims.pop(target.location)
    for _ in range(2):
        with pytest.raises(SlotError) as caught:
            restarted.resize(*args, resize_id="first")
        assert caught.value.message.code == error
    assert not module.path(target_id).exists()
    assert list(backend.claims) == [source.location]
    assert backend.jobs == {}
    assert restarted.get(source.id, source.owner).size_gib == 20
    assert restarted.assess(ResourceIntent(owner=source.owner, volumes=[request])).feasible
    with pytest.raises(SlotPending):
        restarted.resize(*args, resize_id="second")
    assert len(backend.jobs) == 1


@pytest.mark.parametrize("partial_creation", [False, True])
def test_shrink_destination_creation_failure_leaves_only_source(storage, monkeypatch, partial_creation):
    module, backend = storage
    request = VolumeRequest(id="home-a", kind="home", mount_path="/home/owner", size_gib=20)
    source = module.create("owner-a", request)
    create = module.create

    def failed_create(owner, request, **options):
        if partial_creation:
            create(owner, request, **options)
            module.path(request.id).unlink()
            raise subprocess.CalledProcessError(1, "create")
        raise SlotError("storage.capacity_unavailable")

    monkeypatch.setattr(module, "create", failed_create)
    with pytest.raises(SlotError) as caught:
        module.resize(source.id, source.owner, 10)
    assert caught.value.message.code == ("storage.copy_failed" if partial_creation else "storage.capacity_unavailable")
    assert list(backend.claims) == [source.location]
    assert backend.jobs == {}
    assert list(module.root.glob("*.json")) == [module.path(source.id)]
    assert module.get(source.id, source.owner) == source


def test_expansion_patches_mounted_claim_in_place(storage):
    module, backend = storage
    request = VolumeRequest(id="home-a", kind="home", mount_path="/home/owner", size_gib=20)
    source = module.create("owner-a", request)
    backend.pods = [{"status": {"phase": "Running"}, "spec": {"volumes": [
        {"persistentVolumeClaim": {"claimName": source.location}},
    ]}}]
    expanded = module.resize(source.id, source.owner, 30)
    assert (expanded.location, expanded.size_gib) == (source.location, 30)
    assert backend.claims[source.location]["spec"]["resources"]["requests"]["storage"] == "30Gi"
    assert backend.jobs == {}


def test_storage_usage_waits_for_physical_volume_cleanup(storage):
    module, backend = storage
    source = module.create("owner-a", VolumeRequest(id="work-a", kind="work", mount_path="/workspace", size_gib=20))
    claim = backend.claims[source.location]
    claim["spec"]["volumeName"] = "disk-a"
    backend.persistent_volumes["disk-a"] = {"spec": {"claimRef": {"uid": claim["metadata"]["uid"]}}}
    with pytest.raises(SlotPending):
        module.delete(source.id, source.owner)
    assert backend.claims == {}
    assert module.resources().used["storage"] == 20
    restarted = Module(module.context, run=backend)
    with pytest.raises(SlotPending):
        restarted.delete(source.id, source.owner)
    backend.persistent_volumes.clear()
    restarted.delete(source.id, source.owner)
    assert restarted.resources().used["storage"] == 0


def test_capacity_assessment_accounts_for_quota_without_creating_volumes(storage, monkeypatch):
    module, backend = storage
    module.context.options["pools"] = [{"name": "disk-fixture", "path": "/fixture", "storage_class": "data", "buffer_percent": 10}]
    monkeypatch.setattr("tenon_storage_rawfile.module.os.statvfs", lambda path: SimpleNamespace(
        f_blocks=100, f_bavail=100, f_frsize=2**30))
    original = module.create("owner", VolumeRequest(id="home", kind="home", mount_path="/home/owner", size_gib=40))
    intent = ResourceIntent(owner="owner", volumes=[
        VolumeRequest(id="home", kind="home", mount_path="/home/owner", size_gib=40),
        VolumeRequest(id="work", kind="work", mount_path="/workspace", size_gib=50),
    ])
    assert module.assess(intent).feasible
    intent.volumes[1].size_gib = 51
    assessment = module.assess(intent)
    assert not assessment.feasible
    assert assessment.reason.code == "storage.capacity_unavailable"
    assert list(backend.claims) == [original.location]
    assert len(list(module.root.glob("*.json"))) == 1


def test_reported_capacity_excludes_disk_buffer_and_unavailable_space(storage, monkeypatch):
    module, _ = storage
    module.context.options["pools"] = [{"name": "disk-fixture", "path": "/fixture", "storage_class": "data", "buffer_percent": 10}]
    stats = SimpleNamespace(f_blocks=100, f_bavail=100, f_frsize=2**30)
    monkeypatch.setattr("tenon_storage_rawfile.module.os.statvfs", lambda path: stats)
    module.create("owner", VolumeRequest(id="home", kind="home", mount_path="/home/owner", size_gib=40))
    assert module.resources().total["storage"] == 90
    stats.f_bavail = 20
    usage = module.resources()
    assert usage.used["storage"] == usage.used["home_storage"] == 40
    assert usage.total["storage"] - usage.used["storage"] == 10
    assert usage.used["work_storage"] == 0


class TestRawfileContract(StorageContract):
    @pytest.fixture
    def storage(self, tmp_path):
        class Backend(VolumeBackend):
            def __call__(self, args, **kwargs):
                result = super().__call__(args, **kwargs)
                if args[4] == "create":
                    obj = json.loads(kwargs["input"])
                    if obj["kind"] == "PersistentVolumeClaim":
                        (tmp_path / obj["metadata"]["name"]).mkdir()
                    else:
                        volumes = obj["spec"]["template"]["spec"]["volumes"]
                        source, target = [tmp_path / value["persistentVolumeClaim"]["claimName"] for value in volumes]
                        subprocess.run(["sh", "-c", COPY_SCRIPT, "copy", str(source), str(target)], check=True)
                return result

        backend = Backend()
        backend.copy_complete = True
        return Module(ModuleContext(node_id="node-a", state_directory=tmp_path), run=backend)

    @pytest.fixture
    def owner(self):
        return "contract-owner"

    @pytest.fixture
    def volume_request(self):
        return VolumeRequest(id="volume-a", kind="work", mount_path="/workspace", size_gib=2)

    @pytest.fixture
    def copy_request(self, volume_request):
        return volume_request.model_copy(update={"id": "volume-b"})

    @pytest.fixture
    def grown_size(self):
        return 3

    @pytest.fixture
    def write_volume(self, tmp_path):
        return lambda volume, data: (tmp_path / volume.location / "payload").write_bytes(data)

    @pytest.fixture
    def read_volume(self, tmp_path):
        return lambda volume: (tmp_path / volume.location / "payload").read_bytes()

    @pytest.fixture
    def await_operation(self):
        return lambda call: await_result(call, timeout=2, interval=0.01)


def test_usage_reads_ext4_superblock_subtracting_overhead_and_handles_unprovisioned(tmp_path, monkeypatch):
    backend = VolumeBackend()
    pool_dir = tmp_path / "pool"
    pool_dir.mkdir()
    monkeypatch.setattr(
        "tenon_storage_rawfile.module.os.statvfs",
        lambda _path: SimpleNamespace(f_blocks=4000, f_bavail=4000, f_frsize=1024 ** 3),
    )
    dumpe2fs_output = "\n".join([
        "Block count:              268435456",
        "Reserved block count:     13421772",
        "Overhead clusters:        4362076",
        "Free blocks:              207592380",
        "Block size:               4096",
    ])

    def runner(args, **kwargs):
        if args[0] == "dumpe2fs":
            return SimpleNamespace(stdout=dumpe2fs_output)
        return backend(args, **kwargs)

    module = Module(
        ModuleContext(
            node_id="node-a",
            state_directory=tmp_path / "state",
            options={"pools": [{"name": "data", "path": str(pool_dir), "storage_class": "tenon-rawfile-1"}]},
        ),
        run=runner,
    )
    created = module.create("owner-1", VolumeRequest(id="vol-home", size_gib=1024, kind="home", mount_path="/home/u"))
    unprovisioned = module.usage(created.id, created.owner)
    assert unprovisioned.provisioned is False
    assert unprovisioned.used_bytes is None

    pv_name = f"pvc-uid-{created.location}"
    backend.claims[created.location]["spec"]["volumeName"] = pv_name
    img = pool_dir / pv_name / "disk.img"
    img.parent.mkdir(parents=True)
    img.write_bytes(b"")

    usage = module.usage(created.id, created.owner)
    assert usage.provisioned is True
    assert usage.mounted is False
    expected_capacity = (268435456 - 4362076) * 4096
    expected_used = expected_capacity - 207592380 * 4096
    assert usage.capacity_bytes == expected_capacity
    assert usage.used_bytes == expected_used
    assert usage.available_bytes == (207592380 - 13421772) * 4096
