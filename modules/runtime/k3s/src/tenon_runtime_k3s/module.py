import hashlib
import json
import logging
import re
import subprocess
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from time import monotonic
from uuid import uuid4

from tenon_contracts.handoffs import Image, PortConnection, Snapshot
from tenon_contracts.peer_ssh import FEATURE, SSH_PORT
from tenon_contracts.assessment import ResourceAssessment
from tenon_contracts.messages import ACTIVE_STATES, TaskSpec, TaskStatus
from tenon_contracts.module import ModuleDescriptor, SlotError, SlotPending
from tenon_contracts.resources import ResourceDefinition, ResourceUsage
from tenon_contracts.slots.runtime import Runtime
from tenon_contracts.texts import LocalizedText, Message

from .client import Client
from .image_cache import ImageCache, cache_key
from .manifests import name_for, task_objects
from .options import Options
from .oci import sanitize_snapshot
from .system_disk import DEFAULT_SYSTEM_STORAGE, GIB, SYSTEM_STORAGE, sample as system_disk_sample


logger = logging.getLogger(__name__)
IMAGE_CACHE_RETRY_SECONDS = 30


def workspace_container(pod_status):
    return next((c for c in pod_status.get("containerStatuses", []) if c["name"] == "workspace"), {})


def quantity(value):
    units: dict[str, int | Decimal] = {
        "Ki": 2**10,
        "Mi": 2**20,
        "Gi": 2**30,
        "Ti": 2**40,
        "m": Decimal("0.001"),
    }
    value = str(value)
    for suffix, multiplier in units.items():
        if value.endswith(suffix):
            return Decimal(value[: -len(suffix)]) * multiplier
    return Decimal(value)


class Module(Runtime):
    options_model = Options
    @classmethod
    def check_host(cls, context):
        from .install import check_host

        return check_host(context)

    @classmethod
    def install_host(cls, context):
        from .install import install_host

        install_host(context)

    @classmethod
    def install(cls, context):
        from .install import install

        install(context)

    @classmethod
    def uninstall(cls, context):
        from .install import uninstall

        uninstall(context)

    @classmethod
    def uninstall_host(cls, context):
        from .install import uninstall_host

        uninstall_host(context)

    @classmethod
    def compose(cls, context):
        from .install import compose

        return compose(context)

    descriptor = ModuleDescriptor(
        name="k3s",
        slot="runtime",
        version="0.4.0",
        side="node",
        parameters=Options.model_json_schema(),
        accepts={
            "volume": {"kubernetes-pvc"},
            "image": {"oci-registry", "node-local"},
            "gpu_allocation": {"nvidia-mps", "ascend-device"},
            "readonly_directory": {"local-directory"},
        },
        provides={"snapshot": {"oci-archive"}, FEATURE: {"ssh"}},
        texts={
            "runtime.snapshot_requires_running_task": LocalizedText(
                en="The dev environment must be running before it can be saved.",
                zh_hans="开发环境处于运行中状态时才能保存为镜像。",
            ),
            "runtime.task_ended": LocalizedText(
                en="This task has already ended.", zh_hans="此任务已结束。",
            ),
            "runtime.invalid_expiry": LocalizedText(
                en="The end time must be in the future.", zh_hans="结束时间必须晚于当前时间。",
            ),
            "runtime.invalid_key": LocalizedText(
                en="The SSH public key is invalid.", zh_hans="SSH 公钥格式无效。",
            ),
            "runtime.invalid_resource_request": LocalizedText(
                en="CPU, memory, and system volume requests must be positive whole numbers.",
                zh_hans="CPU、内存和系统卷的申请量必须为正整数。",
            ),
            "runtime.invalid_environment_key": LocalizedText(
                en="An environment variable name is invalid.", zh_hans="环境变量名称无效。",
            ),
        },
        events={
            "workspace_ssh_connected": LocalizedText(en="Workspace SSH connection opened", zh_hans="容器间 SSH 已连接"),
            "workspace_ssh_rejected": LocalizedText(en="Workspace SSH connection rejected", zh_hans="容器间 SSH 连接被拒绝"),
        },
        resources=[
            ResourceDefinition(
                key="cpu",
                unit="cores",
                label=LocalizedText(en="CPU", zh_hans="CPU"),
                default={"interactive": Decimal(2), "batch": Decimal(8)},
                integral=True,
                minimum=Decimal(1),
                step=Decimal(1),
            ),
            ResourceDefinition(
                key="memory",
                unit="GiB",
                label=LocalizedText(en="Memory", zh_hans="内存"),
                default={"interactive": Decimal(4), "batch": Decimal(16)},
                integral=True,
                minimum=Decimal(1),
                step=Decimal(1),
            ),
            ResourceDefinition(
                key="system_storage", unit="GiB", integral=True,
                label=LocalizedText(en="System volume", zh_hans="系统卷"),
                default=Decimal(5), minimum=Decimal(1), step=Decimal(1),
            ),
        ],
    )

    def __init__(self, context, client=None, run=subprocess.run):
        super().__init__(context)
        self.client = client or Client(context.options.get("namespace", "tenon-workloads"))
        self.run = run
        self.image_cache = ImageCache(run)
        self.image_cache_due = 0.0
        self.root = context.state_directory / "runtime"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def record_path(self, task_id):
        return self.root / (hashlib.sha256(task_id.encode()).hexdigest() + ".json")

    def images(self):
        catalog = list(self.context.options.get("images", []))
        installed = self.context.state_directory / "bootstrap" / "catalog.json"
        if installed.exists():
            catalog.extend(json.loads(installed.read_text()))
        images = [
            Image.model_validate(
                {
                    "owner": "shared",
                    "node_id": self.context.node_id,
                    "architecture": self.context.options.get("architecture", "amd64"),
                    **item,
                }
            )
            for item in catalog
        ]
        for image in images:
            if image.node_id != self.context.node_id or image.credentials:
                raise ValueError("runtime.invalid_image_catalog")
        return images

    def capacity(self, nodes):
        resources = {"cpu": ("cpu", 1), "memory": ("memory", 2**30),
                     SYSTEM_STORAGE: ("ephemeral-storage", GIB)}
        total = dict.fromkeys(resources, Decimal(0))
        for node in nodes:
            allocatable = node.get("status", {}).get("allocatable", {})
            for key, (resource, divisor) in resources.items():
                total[key] += quantity(allocatable.get(resource, 0)) / divisor
        return total

    def assess(self, intent):
        nodes = self.client.list("nodes")
        total = self.capacity(nodes)
        used = dict.fromkeys(total, Decimal(0))
        requests = {}
        for path in self.root.glob("*.json"):
            record = json.loads(path.read_text())
            if not record.get("terminal") or record.get("stopping"):
                task = record["task"]
                resources = task["resources"]
                for key in used:
                    used[key] += Decimal(resources.get(key, 0))
                requests[task["id"]] = Decimal(resources.get(SYSTEM_STORAGE, DEFAULT_SYSTEM_STORAGE))
        disk = system_disk_sample(self.client, nodes, total[SYSTEM_STORAGE], requests)
        remaining = {key: value - used[key] for key, value in total.items()}
        remaining[SYSTEM_STORAGE] = Decimal(disk.available_bytes) / GIB if disk else Decimal(0)
        defaults = {"cpu": Decimal(1), "memory": Decimal(1), SYSTEM_STORAGE: DEFAULT_SYSTEM_STORAGE}
        quantities = {key: intent.resources.get(key, default) for key, default in defaults.items()}
        if any(value < 1 or value != value.to_integral_value() for value in quantities.values()):
            return ResourceAssessment(
                feasible=False, quantities=quantities, reason=Message(code="runtime.invalid_resource_request")
            )
        feasible = all(value <= remaining[key] for key, value in quantities.items())
        return ResourceAssessment(
            feasible=feasible,
            quantities=quantities,
            reason=None if feasible else Message(code="runtime.capacity_unavailable"),
        )

    def read(self, task_id):
        try:
            return json.loads(self.record_path(task_id).read_text())
        except FileNotFoundError:
            raise SlotError("task.unavailable") from None

    def save(self, task_id, record):
        path = self.record_path(task_id)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(record))
        temporary.chmod(0o600)
        temporary.replace(path)

    def start(self, task, inputs):
        if task.node_id != self.context.node_id:
            raise SlotError("task.wrong_node", node_id=self.context.node_id)
        if self.record_path(task.id).exists():
            record = self.read(task.id)
            if record["task"] != task.model_dump(mode="json"):
                raise SlotError("task.conflict", task_id=task.id)
            return self.status(task.id)
        objects = task_objects(task, inputs, self.context.options, state_directory=self.context.state_directory)
        record = {
            "task": task.model_dump(mode="json"),
            "objects": [(o["kind"], o["metadata"]["name"]) for o in objects],
            "preparing": objects,
            "image_reference": inputs.image.reference if inputs.image else task.image,
        }
        if inputs.image and inputs.image.form == "oci-registry":
            if image_cache := cache_key(inputs.image.reference, inputs.image.digest):
                record["image_cache"] = image_cache
        self.save(task.id, record)
        return self.status(task.id)

    def status(self, task_id):
        record = self.read(task_id)
        if record.get("stopping"):
            return self.stop(task_id)
        if record.get("terminal"):
            return TaskStatus.model_validate(record["terminal"])
        if record.get("preparing") and not record.get("submission_attempted"):
            for obj in record["preparing"]:
                if obj["kind"] in {"Pod", "Job"}:
                    record["submission_attempted"] = True
                    self.save(task_id, record)
                self.client.ensure(obj)
            del record["preparing"]
            self.save(task_id, record)
        task = TaskSpec.model_validate(record["task"])
        name = name_for(task_id)
        pods = self.client.list("pods", "tenon.dev/task-key=" + name)
        workload = self.client.get("Job" if task.kind == "batch" else "Pod", name)
        status = self._observed_status(record, task, pods, workload)
        if status.state == "running":
            self._set_service_port(status, self.client.get("Service", name))
        self._save_status(record, status)
        return status

    def _observed_status(self, record, task, pods, workload):
        task_id = task.id
        state, started_at = record.get("state", "queued"), record.get("started_at")
        if workload is None:
            status = TaskStatus(
                id=task_id,
                state="failed",
                error=Message(code="runtime.workload_missing"),
                started_at=started_at,
                ended_at=datetime.now(timezone.utc),
            )
        else:
            self.client.check_owner(workload, task_id)
            status = TaskStatus(id=task_id, state=state, usage=task.resources, started_at=started_at)
            for pod in pods:
                self.client.check_owner(pod, task_id)
                current = pod.get("status", {})
                container = workspace_container(current)
                terminated = container.get("state", {}).get("terminated")
                if terminated:
                    code = terminated["exitCode"]
                    status = TaskStatus(
                        id=task_id,
                        state="ended" if code == 0 else "failed",
                        exit_code=code,
                        started_at=started_at or terminated.get("startedAt"),
                        ended_at=terminated.get("finishedAt") or datetime.now(timezone.utc),
                    )
                    break
                if current.get("phase") in {"Failed", "Succeeded"}:
                    status = TaskStatus(
                        id=task_id,
                        state="failed",
                        error=Message(code="runtime.exit_unknown"),
                        started_at=started_at,
                        ended_at=datetime.now(timezone.utc),
                    )
                    break
                if (container.get("started") is True and container.get("state", {}).get("running") is not None
                        and not pod["metadata"].get("deletionTimestamp")):
                    status.state = "running"
                    if status.started_at is None:
                        status.started_at = datetime.now(timezone.utc)
                elif status.state == "queued" and not pod.get("spec", {}).get("schedulingGates"):
                    status.state = "starting"
        return status

    def _set_service_port(self, status, service):
        if service:
            self.client.check_owner(service, status.id)
            status.port = service.get("spec", {}).get("ports", [{}])[0].get("nodePort")

    def _save_status(self, record, status):
        if status.state not in ACTIVE_STATES:
            record["terminal"] = status.model_dump(mode="json")
            self.save(status.id, record)
        elif status.state != record.get("state", "queued"):
            record["state"] = status.state
            if status.started_at is not None:
                record["started_at"] = status.started_at.isoformat()
            self.save(status.id, record)

    def stop(self, task_id):
        record = self.read(task_id)
        record["stopping"] = True
        record.pop("preparing", None)
        self.save(task_id, record)
        try:
            captured = self.logs(task_id, 10000)
        except (OSError, ValueError, subprocess.SubprocessError):
            captured = ""
        if captured:
            log = self.record_path(task_id).with_suffix(".log")
            temporary = log.with_suffix(".log.tmp")
            temporary.write_text(captured[-1024 * 1024 :])
            temporary.chmod(0o600)
            temporary.replace(log)
        for kind, name in reversed(record["objects"]):
            self.client.delete(kind, name, task_id)
        for pod in self.client.list("pods", "tenon.dev/task-key=" + name_for(task_id)):
            self.client.delete("Pod", pod["metadata"]["name"], task_id)
        remaining = self.client.list("pods", "tenon.dev/task-key=" + name_for(task_id))
        if any(pod.get("status", {}).get("phase") not in {"Failed", "Succeeded"} for pod in remaining):
            return TaskStatus(id=task_id, state=record.get("state", "starting"),
                              started_at=record.get("started_at"), usage=record["task"]["resources"])
        status = (
            TaskStatus.model_validate(record["terminal"])
            if record.get("terminal")
            else TaskStatus(id=task_id, state="ended", started_at=record.get("started_at"),
                            ended_at=datetime.now(timezone.utc))
        )
        record["terminal"] = status.model_dump(mode="json")
        record.pop("stopping", None)
        self.save(task_id, record)
        return status

    def workspace_ssh_endpoint(self, task_id: str, owner: str) -> PortConnection | None:
        from ipaddress import ip_address

        try:
            record = self.read(task_id)
        except SlotError as exc:
            if exc.message.code == "task.unavailable":
                return None
            raise
        task = record["task"]
        if (task["owner"] != owner or FEATURE not in task.get("extensions", {})
                or not record.get("started_at") or record.get("terminal") or record.get("stopping")):
            return None
        name = name_for(task_id)
        pods = self.client.list("Pod", f"tenon.dev/task-key={name}") if task["kind"] == "batch" else [
            self.client.get("Pod", name)
        ]
        for pod in pods:
            if not pod:
                continue
            self.client.check_owner(pod, task_id)
            status = pod.get("status", {})
            if (pod["metadata"].get("deletionTimestamp") or not status.get("podIP")
                    or workspace_container(status).get("state", {}).get("running") is None):
                continue
            return PortConnection(host=str(ip_address(status["podIP"])), port=SSH_PORT)
        return None

    def list_tasks(self):
        return self._observe_tasks()[0]

    def _observe_tasks(self):
        tasks = []
        pending = []
        for path in self.root.glob("*.json"):
            record = json.loads(path.read_text())
            if record.get("acknowledged"):
                continue
            if record.get("stopping") or (record.get("preparing") and not record.get("submission_attempted")):
                tasks.append(self.status(record["task"]["id"]))
            elif record.get("terminal"):
                tasks.append(TaskStatus.model_validate(record["terminal"]))
            else:
                pending.append((record, TaskSpec.model_validate(record["task"])))
        if not pending and all(task.state not in ACTIVE_STATES for task in tasks):
            return tasks, []

        # Include same-name replacements even when they lack Tenon labels, so ownership is checked.
        pods = self.client.list("pods")
        if not pending:
            return tasks, pods
        services = {obj["metadata"]["name"]: obj for obj in self.client.list("services")}
        jobs = {}
        if any(task.kind == "batch" for _, task in pending):
            jobs = {obj["metadata"]["name"]: obj for obj in self.client.list("jobs")}
        pods_by_name = {}
        pods_by_task = defaultdict(list)
        for pod in pods:
            metadata = pod["metadata"]
            pods_by_name[metadata["name"]] = pod
            if task_key := metadata.get("labels", {}).get("tenon.dev/task-key"):
                pods_by_task[task_key].append(pod)

        observed = []
        for record, task in pending:
            name = name_for(task.id)
            workload = (jobs if task.kind == "batch" else pods_by_name).get(name)
            status = self._observed_status(record, task, pods_by_task.get(name, []), workload)
            if status.state == "running":
                self._set_service_port(status, services.get(name))
            observed.append((record, status))
        # Validate the entire batch before recording state transitions.
        for record, status in observed:
            self._save_status(record, status)
            tasks.append(status)
        return tasks, pods

    def acknowledge(self, task_id):
        record = self.read(task_id)
        if not record.get("terminal") or record.get("stopping"):
            raise SlotPending(reason="task.cleanup_pending", task_id=task_id)
        record["acknowledged"] = True
        self.save(task_id, record)
        if record.get("image_cache"):
            self.clean_image_cache(force=True)

    def clean_image_cache(self, *, force=False):
        if not force and monotonic() < self.image_cache_due:
            return
        self.image_cache_due = monotonic() + IMAGE_CACHE_RETRY_SECONDS
        records = [json.loads(path.read_text()) for path in self.root.glob("*.json")]
        pending = [record for record in records if record.get("acknowledged") and record.get("image_cache")]
        if not pending:
            return
        requests = {tuple(record["image_cache"]) for record in pending}
        protected = {image.reference for image in self.images()}
        for record in records:
            if not record.get("acknowledged"):
                protected.add(record.get("image_reference") or record["task"]["image"])
                if record.get("image_cache"):
                    protected.add(record["image_cache"][1])
        try:
            _, wait = self.image_cache.evict(requests, protected)
        except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
            logger.warning("Task image cache cleanup will be retried: %s", type(error).__name__)
            return
        for record in pending:
            if tuple(record["image_cache"]) not in wait:
                del record["image_cache"]
                self.save(record["task"]["id"], record)

    def resources(self):
        return self.observe()[1]

    def observe(self) -> tuple[list[TaskStatus], ResourceUsage]:
        nodes = self.client.list("nodes")
        total = self.capacity(nodes)
        tasks, pods = self._observe_tasks()
        active = [task for task in tasks if task.state in ACTIVE_STATES]
        used = {key: sum(task.usage.get(key, 0) for task in active) for key in total}
        requests = {task.id: task.usage.get(SYSTEM_STORAGE, DEFAULT_SYSTEM_STORAGE) for task in active}
        used[SYSTEM_STORAGE] = sum(requests.values())
        disk = system_disk_sample(self.client, nodes, total[SYSTEM_STORAGE], requests, pods=pods)
        total[SYSTEM_STORAGE] = used[SYSTEM_STORAGE] + (Decimal(disk.available_bytes) / GIB if disk else 0)
        return tasks, ResourceUsage(total=total, used=used, system_disk=disk)

    def expire(self, now):
        ended = []
        for path in self.root.glob("*.json"):
            record = json.loads(path.read_text())
            if record.get("acknowledged"):
                continue
            task = TaskSpec.model_validate(record["task"])
            if not record.get("terminal") and task.expires_at and task.expires_at <= now:
                ended.append(self.stop(task.id))
        self.clean_image_cache()
        return ended

    def extend(self, task_id, expires_at):
        status = self.status(task_id)
        if status.state not in ACTIVE_STATES:
            raise SlotError("runtime.task_ended")
        record = self.read(task_id)
        task = TaskSpec.model_validate(record["task"])
        if task.kind != "interactive" or expires_at <= datetime.now(timezone.utc):
            raise SlotError("runtime.invalid_expiry")
        task.expires_at = expires_at
        self.client.call(
            "annotate",
            "pod",
            name_for(task_id),
            "tenon.dev/expires-at=" + expires_at.isoformat(),
            "--overwrite",
            "-o",
            "json",
        )
        record["task"] = task.model_dump(mode="json")
        self.save(task_id, record)
        return status

    def logs(self, task_id, tail=200):
        self.read(task_id)
        pods = self.client.list("pods", "tenon.dev/task-key=" + name_for(task_id))
        output = []
        for pod in pods:
            self.client.check_owner(pod, task_id)
            output.append(self.client.logs(pod["metadata"]["name"], tail))
        if output:
            return "\n".join(output)
        log = self.record_path(task_id).with_suffix(".log")
        return "\n".join(log.read_text().splitlines()[-tail:]) if log.exists() else ""

    def set_authorized_keys(self, task_id, keys):
        record = self.read(task_id)
        if record.get("stopping") or self.status(task_id).state not in ACTIVE_STATES:
            raise SlotError("runtime.task_ended")
        for key in keys:
            if "\n" in key or "\r" in key:
                raise SlotError("runtime.invalid_key")
        name = name_for(task_id)
        secret = self.client.get("Secret", name)
        if secret is None:
            raise FileNotFoundError("runtime.secret_missing")
        self.client.check_owner(secret, task_id)
        self.client.call(
            "patch",
            "secret",
            name,
            "--type=merge",
            "-p",
            json.dumps(
                {
                    "metadata": {"resourceVersion": secret["metadata"]["resourceVersion"]},
                    "stringData": {"authorized_keys": "\n".join(keys) + "\n"},
                }
            ),
            "-o",
            "json",
        )
        record["task"]["identity"]["ssh_keys"] = keys
        self.save(task_id, record)

    def snapshot(self, task_id, owner):
        record = self.read(task_id)
        if record["task"]["owner"] != owner:
            raise SlotError("task.unavailable")
        if record.get("stopping") or record.get("terminal"):
            raise SlotError("runtime.snapshot_requires_running_task")
        pods = self.client.list("pods", "tenon.dev/task-key=" + name_for(task_id))
        if len(pods) != 1:
            raise SlotError("runtime.snapshot_requires_running_task")
        pod = pods[0]
        self.client.check_owner(pod, task_id)
        status = pod.get("status", {})
        workspace = workspace_container(status)
        if (pod["metadata"].get("deletionTimestamp") or status.get("phase") != "Running"
                or workspace.get("state", {}).get("running") is None):
            raise SlotError("runtime.snapshot_requires_running_task")
        match = re.fullmatch(r"containerd://([a-f0-9]{64})", workspace.get("containerID", ""))
        if not match:
            raise ValueError("runtime.invalid_container")
        container = match[1]
        command = [
            self.context.options.get("nerdctl", "nerdctl"),
            "--address",
            "/run/k3s/containerd/containerd.sock",
            "--namespace",
            "k8s.io",
        ]
        identifier = uuid4().hex
        reference = "localhost/tenon-snapshot:" + identifier
        location = self.root / (identifier + ".oci.tar")
        raw = self.root / (identifier + ".raw.tar")
        try:
            self.run(
                [*command, "commit", "--pause=true", "--format", "oci", container, reference],
                check=True,
                capture_output=True,
                timeout=300,
            )
            self.run(
                ["k3s", "ctr", "--namespace", "k8s.io", "images", "export", str(raw), reference],
                check=True,
                capture_output=True,
                timeout=300,
            )
            raw.chmod(0o600)
            sanitize_snapshot(raw, location)
        finally:
            try:
                raw.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Snapshot %s raw archive cleanup failed (%s)", identifier, type(exc).__name__)
            try:
                self.run(["k3s", "ctr", "--namespace", "k8s.io", "images", "rm", reference],
                         check=False, capture_output=True, timeout=60)
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("Snapshot %s temporary image cleanup failed (%s)", identifier, type(exc).__name__)
        return Snapshot(
            id=identifier,
            owner=owner,
            task_id=task_id,
            node_id=self.context.node_id,
            form="oci-archive",
            location=str(location),
            size_bytes=location.stat().st_size,
        )

    def release_snapshot(self, snapshot_id):
        if not re.fullmatch(r"[a-f0-9]{32}", snapshot_id):
            raise ValueError("runtime.invalid_snapshot")
        (self.root / (snapshot_id + ".oci.tar")).unlink(missing_ok=True)
