"""Validate intents, assemble handoffs, and invoke the selected slots."""

import logging
import threading
import traceback
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import ValidationError

from tenon_contracts.handoffs import TaskInputs
from tenon_contracts.events import ModuleEvent
from tenon_contracts.assessment import ResourceAssessment
from tenon_contracts.messages import (
    ACTIVE_STATES,
    CapabilityReport,
    Command,
    NodeReport,
    Operation,
    Reply,
    TaskSpec,
    TaskStatus,
)
from tenon_contracts.module import SlotError, SlotPending
from tenon_contracts.resources import ResourceUsage
from tenon_contracts.slots.build import BuildResult
from tenon_contracts.texts import Message

from ..autonomy import stop_expired
from ..datasets import Datasets
from ..events import Events
from ..operations import Operations
from ..peer_ssh import PeerBroker
from tenon_contracts.peer_ssh import FEATURE, PeerIdentity
from ..state import read_json, write_json
from ..sync import Streams
from .payloads import parse_payload

logger = logging.getLogger(__name__)


class NodeEngine:
    def __init__(
        self,
        node_id: str,
        architecture: Literal["amd64", "arm64"],
        slots: dict,
        state_directory: Path,
        features=None,
        datasets: Datasets | None = None,
    ):
        self.node_id = node_id
        self.architecture = architecture
        self.slots = slots
        self.directory = state_directory
        self.features = dict(features or {})
        self.peer: PeerBroker | None = None
        self.datasets = datasets
        self.streams = Streams(state_directory / "streams", receiver=self.receive_dataset_file)
        self.lock = threading.RLock()
        self.state_path = state_directory / "node-state.json"
        self.state = read_json(self.state_path, {"maintenance": False, "tasks": {}, "allocations": {}})
        self.state.setdefault("builds", {})
        self.state.setdefault("build_results", {})
        self.state.setdefault("build_cleanup", {})
        self.state.setdefault("snapshot_cleanup", [])
        self.active_snapshots: set[str] = set()
        self.state.setdefault("terminal_tasks", {})
        self.operations = Operations(state_directory / "operations", self.streams)
        self.events = Events(state_directory / "events")
        for slot in self.slots.values():
            if hasattr(slot, "context"):
                slot.context.bind_events(self.events.publish)

    def configure_peer_ssh(self):
        runtime = self.slot("runtime")
        capable = bool(runtime.descriptor.provides.get(FEATURE))
        enabled = capable and self.features.get(FEATURE, False)
        self.features[FEATURE] = enabled
        if enabled or (capable and any(FEATURE in spec.get("extensions", {}) for spec in self.state["tasks"].values())):
            self.peer = PeerBroker(self.directory / "peer-ssh", runtime.workspace_ssh_endpoint, self.audit_peer)
            for task_id, spec in self.state["tasks"].items():
                value = spec.get("extensions", {}).get(FEATURE)
                if value and task_id not in self.state["terminal_tasks"]:
                    try:
                        self.peer.prepare(task_id, PeerIdentity.model_validate(value))
                    except (OSError, ValueError):
                        logger.exception("Could not restore workspace SSH for %s", task_id)

    def audit_peer(self, source, target, connected):
        self.events.publish(ModuleEvent(
            slot="runtime", code="workspace_ssh_connected" if connected else "workspace_ssh_rejected",
            task_id=source, parameters={"target_task": target, "node": self.node_id},
        ))

    def save(self):
        with self.lock:
            write_json(self.state_path, self.state)

    def slot(self, name):
        if name not in self.slots:
            raise SlotError("slot.unavailable", slot=name)
        return self.slots[name]

    def require_feature(self, name):
        if not self.features.get(name, False):
            raise SlotError("feature.disabled", feature=name)

    def dataset_service(self) -> Datasets:
        if self.datasets is None:
            raise SlotError("datasets.unavailable")
        return self.datasets

    def receive_dataset_file(self, payload, chunks):
        self.require_feature("dataset_sync")
        self.dataset_service().receive_file(payload["session_id"], payload["path"], payload["offset"], chunks)

    def usage(self, runtime_usage: ResourceUsage | None = None):
        if runtime_usage is None:
            runtime_usage = self.slot("runtime").resources()
        other_usage = (
            self.slots[name].resources()
            for name in ("storage", "registry", "gpu")
            if name in self.slots
        )
        return ResourceUsage.combine([runtime_usage, *other_usage])

    def capabilities(self):
        return CapabilityReport(
            node_id=self.node_id,
            architecture=self.architecture,
            modules=[slot.descriptor for slot in self.slots.values()],
            features=self.features,
            resources=self.usage(),
            gpus=self.slots["gpu"].inventory() if "gpu" in self.slots else [],
            gpu_explanation=self.slots["gpu"].explanation() if "gpu" in self.slots else None,
            images=[image.model_copy(update={"credentials": {}}) for image in self.slot("runtime").images()],
        )

    def report(self):
        runtime_tasks, runtime_usage = self.slot("runtime").observe()
        tasks = {task.id: task for task in runtime_tasks}
        tasks.update({
            task_id: TaskStatus.model_validate(status)
            for task_id, status in self.state["terminal_tasks"].items()
            if task_id in self.state["tasks"]
        })
        usage = self.usage(runtime_usage)
        metrics = self.slots["metrics"].sample() if "metrics" in self.slots else {}
        return NodeReport(
            node_id=self.node_id,
            observed_at=datetime.now(timezone.utc),
            maintenance=self.state["maintenance"],
            tasks=list(tasks.values()),
            usage=usage,
            metrics=metrics,
            events=self.events.pending(),
            sync=[*self.operations.reports(), *self.streams.reports()],
        )

    def release(self, task_id):
        allocation = self.state["allocations"].get(task_id)
        if allocation is None and self.state["tasks"].get(task_id, {}).get("gpus"):
            recovered = self.slot("gpu").lookup(task_id)
            if recovered is not None:
                allocation = recovered.id
                self.state["allocations"][task_id] = allocation
                self.save()
        if allocation is not None:
            self.slot("gpu").release(allocation)
            del self.state["allocations"][task_id]
            self.save()

    def status(self, task_id):
        if task_id in self.state["terminal_tasks"]:
            return TaskStatus.model_validate(self.state["terminal_tasks"][task_id])
        return self.slot("runtime").status(task_id)

    def stop(self, task_id):
        if self.peer:
            self.peer.revoke(task_id)
        runtime = self.slot("runtime")
        try:
            status = runtime.stop(task_id)
        except SlotError as exc:
            if exc.message.code != "task.unavailable" or (
                task_id not in self.state["tasks"] and task_id not in self.state["terminal_tasks"]
            ):
                raise
            # Preparation can fail before a runtime record exists. Keep a durable result
            # so cancellation, expiry, and acknowledgement can all be retried.
            if task_id not in self.state["terminal_tasks"]:
                self.state["terminal_tasks"][task_id] = TaskStatus(
                    id=task_id, state="ended", ended_at=datetime.now(timezone.utc)
                ).model_dump(mode="json")
                self.save()
            status = self.status(task_id)
        if status.state not in ACTIVE_STATES:
            self.release(task_id)
        elif task_id in self.state["allocations"] or self.state["tasks"].get(task_id, {}).get("gpus"):
            self.slot("gpu").reconcile(task_id, stopping=True)
        return status

    def start(self, task: TaskSpec):
        if task.node_id != self.node_id:
            raise SlotError("task.wrong_node", node_id=self.node_id)
        recorded = self.state["tasks"].get(task.id)
        if recorded is not None:
            if recorded != task.model_dump(mode="json"):
                raise SlotError("task.conflict", task_id=task.id)
            try:
                return self.status(task.id)
            except SlotError as exc:
                if exc.message.code != "task.unavailable":
                    raise
        if task.id in self.state["terminal_tasks"]:
            return self.status(task.id)
        if self.state["maintenance"]:
            raise SlotError("node.maintenance")
        if task.expires_at is not None and task.expires_at <= datetime.now(timezone.utc):
            raise SlotError("task.expired", task_id=task.id)
        if peer := task.extensions.get(FEATURE):
            if not self.peer:
                raise SlotError("feature.disabled", feature=FEATURE)
            self.peer.prepare(task.id, PeerIdentity.model_validate(peer))
        self.state["tasks"][task.id] = task.model_dump(mode="json")
        self.save()
        inputs = TaskInputs()
        for volume in task.volumes:
            inputs.volumes.append(self.slot("storage").create(task.owner, volume))
        catalog = self.slot("runtime").images()
        inputs.image = next((image for image in catalog if task.image in {image.id, image.reference}), None)
        if inputs.image is None and "registry" in self.slots:
            inputs.image = self.slot("registry").get(task.image, task.image_owner or task.owner)
        if inputs.image is None:
            raise SlotError("image.unavailable", image_id=task.image)
        if task.public_datasets:
            self.require_feature("public_datasets")
            if self.datasets is None:
                raise SlotError("datasets.unavailable")
            inputs.datasets = [self.datasets.handoff(value) for value in task.public_datasets]
        if task.gpus:
            inputs.gpu = self.slot("gpu").allocate(task.id, task.gpus)
            self.state["allocations"][task.id] = inputs.gpu.id
            self.save()
        try:
            result = self.slot("runtime").start(task, inputs)
        except Exception:
            # Persist the intent when a backend may have started work before losing its reply.
            try:
                current = self.slot("runtime").status(task.id)
            except SlotError as exc:
                if exc.message.code != "task.unavailable":
                    raise
                self.release(task.id)
            else:
                self.state["tasks"][task.id] = task.model_dump(mode="json")
                self.save()
                if current.state not in ACTIVE_STATES:
                    self.release(task.id)
            raise
        self.state["tasks"][task.id] = task.model_dump(mode="json")
        self.save()
        if result.state not in ACTIVE_STATES:
            self.release(task.id)
        return result

    def tick(self):
        with self.lock:
            runtime = self.slot("runtime")
            specs = [TaskSpec.model_validate(value) for value in self.state["tasks"].values()]
            now = datetime.now(timezone.utc)
            stopped = {status.id: status for status in stop_expired(self.stop, specs, now)}
            # Runtime expiry also covers its own durable records after an interrupted dispatch.
            stopped.update((status.id, status) for status in runtime.expire(now))
            tasks = {status.id: status for status in runtime.list_tasks()}
            for spec in specs:
                if not spec.gpus or "gpu" not in self.slots or spec.id in stopped:
                    continue
                if spec.id not in self.state["allocations"]:
                    recovered = self.slot("gpu").lookup(spec.id)
                    if recovered is None:
                        continue
                    self.state["allocations"][spec.id] = recovered.id
                    self.save()
                try:
                    # An omitted task may already be acknowledged or have no runtime record.
                    status = tasks.get(spec.id) or runtime.status(spec.id)
                except SlotError as exc:
                    if exc.message.code != "task.unavailable":
                        raise
                    self.release(spec.id)
                else:
                    if status.state in ACTIVE_STATES:
                        self.slot("gpu").reconcile(spec.id)
            for status in (stopped | tasks).values():
                if status.state not in ACTIVE_STATES:
                    self.stop(status.id)
            for build_id in list(self.state["build_cleanup"]):
                self.release_build_result(build_id)
            for build_id in list(self.state["builds"]):
                try:
                    result = self.slot("build").status(build_id)
                except (KeyError, FileNotFoundError):
                    self.release_build_access(build_id)
                else:
                    if result.state in {"completed", "failed"}:
                        if result.state == "failed":
                            self.slot("build").release_result(build_id)
                        self.release_build_access(build_id)
        with self.lock:
            snapshots = set(self.state["snapshot_cleanup"]) - self.active_snapshots
        for snapshot_id in snapshots:
            self.release_snapshot(snapshot_id)
        self.operations.clean_expired()
        clean_archives = getattr(self.slots.get("registry"), "clean_temporary_archives", None)
        if clean_archives:
            clean_archives()

    def release_build_result(self, build_id):
        try:
            self.slot("build").release_result(build_id)
        except OSError:
            logger.warning("Temporary build archive cleanup will be retried for %s", build_id)
        else:
            with self.lock:
                if self.state["build_cleanup"].pop(build_id, None):
                    self.save()

    def release_build_access(self, build_id):
        if "registry" in self.slots:
            self.slot("registry").release_build_access(build_id)
        with self.lock:
            self.state["builds"].pop(build_id, None)
            self.save()

    def release_snapshot(self, snapshot_id, command=None):
        try:
            self.slot("runtime").release_snapshot(snapshot_id)
        except Exception as exc:
            if command is not None:
                self.command_failure(command, exc, stage="snapshot cleanup")
            else:
                logger.warning("Snapshot %s cleanup will be retried (%s)", snapshot_id, type(exc).__name__)
        else:
            with self.lock:
                if snapshot_id in self.state["snapshot_cleanup"]:
                    self.state["snapshot_cleanup"].remove(snapshot_id)
                    try:
                        self.save()
                    except OSError as exc:
                        self.state["snapshot_cleanup"].append(snapshot_id)
                        logger.warning("Snapshot %s cleanup result could not be recorded (%s)",
                                       snapshot_id, type(exc).__name__)

    def assess(self, intent):
        result = ResourceAssessment(feasible=True, quantities=dict(intent.resources), gpus=intent.gpus)
        if self.state["maintenance"]:
            return ResourceAssessment(feasible=False, reason=Message(code="node.maintenance"))
        for slot in ("runtime", "storage", "gpu"):
            if slot == "gpu" and slot not in self.slots:
                if intent.gpus or intent.allocation_requests:
                    self.slot(slot)
                continue
            assessed = self.slot(slot).assess(intent)
            result.quantities.update(assessed.quantities)
            result.allocations.update(assessed.allocations)
            if slot == "gpu":
                result.gpus = assessed.gpus
            if not assessed.feasible:
                result.feasible = False
                result.reason = assessed.reason
        return result

    def handle(self, command: Command) -> Reply:
        try:
            payload = parse_payload(command.operation, command.payload)
        except ValidationError:
            logger.info("Invalid command %r (%s)", command.id, command.operation.value)
            return Reply(id=command.id, ok=False, error=Message(
                code="command.invalid", parameters={"operation": command.operation.value}
            ))
        execute = partial(self.execute_reply, payload=payload)
        bulk = {
            Operation.IMAGE_EXPORT,
            Operation.IMAGE_IMPORT,
            Operation.IMAGE_SAVE,
            Operation.IMAGE_BUILD,
            Operation.BUILD_CANCEL,
            Operation.DATASETS_IMPORT,
            Operation.DATASETS_DOWNLOAD,
            Operation.DATASETS_MANIFEST,
        }
        if command.operation in bulk:
            try:
                return self.operations.request(command, execute,
                    cache_result=command.operation != Operation.DATASETS_IMPORT)
            except Exception as exc:
                return self.command_failure(command, exc, stage="bulk scheduling")
        if command.operation == Operation.DATASETS_LIST:
            # Listing reads the dataset filesystem independently of task and slot state.
            return execute(command)
        with self.lock:
            return execute(command)

    @staticmethod
    def command_failure(command, exc, *, stage="execution"):
        # Preserve component and location without printing exception arguments, command lines or payloads.
        frames = " <- ".join(f"{frame.f_globals.get('__name__')}.{frame.f_code.co_name}:{line}"
                             for frame, line in reversed(list(traceback.walk_tb(exc.__traceback__))))
        logger.error("Command %r (%s) failed during %s: %s at %s",
                     command.id, command.operation.value, stage, type(exc).__name__, frames)
        return Reply(id=command.id, ok=False, error=Message(
            code="command.failed", parameters={"operation": command.operation.value}
        ))

    def execute_reply(self, command: Command, payload) -> Reply:
        try:
            result = self.execute(command.operation, payload, command=command)
            if hasattr(result, "model_dump"):
                result = result.model_dump(mode="json")
            return Reply(id=command.id, ok=True, data=result or {})
        except SlotError as exc:
            return Reply(id=command.id, ok=False, error=exc.message)
        except Exception as exc:
            return self.command_failure(command, exc)

    def save_image(self, payload, command):
        self.require_feature("save_environment")
        registry = self.slot("registry")
        owner, image_id = payload["owner"], payload["image_id"]
        try:
            return registry.get(image_id, owner).model_copy(update={"credentials": {}})
        except SlotError as exc:
            if exc.message.code != "image.unavailable":
                raise
        snapshot = self.slot("runtime").snapshot(payload["task_id"], owner)
        try:
            with self.lock:
                self.active_snapshots.add(snapshot.id)
                self.state["snapshot_cleanup"].append(snapshot.id)
                self.save()
            return registry.store(snapshot, owner, image_id).model_copy(update={"credentials": {}})
        finally:
            try:
                self.release_snapshot(snapshot.id, command)
            finally:
                with self.lock:
                    self.active_snapshots.discard(snapshot.id)

    def execute_peer(self, operation, payload):
        self.require_feature(FEATURE)
        if self.peer is None:
            raise SlotError("feature.disabled", feature=FEATURE)
        if operation == Operation.PEER_KEYS:
            return self.peer.keys(str(payload["task_id"]))
        if operation == Operation.PEER_LEASES:
            grants = {str(item.task_id): item for item in payload["leases"]}
            owners = {key: task["owner"] for key, task in self.state["tasks"].items()
                      if FEATURE in task.get("extensions", {}) and key not in self.state["terminal_tasks"]}
            self.peer.lease(grants, owners)
        elif operation == Operation.PEER_PENDING:
            return {"requests": self.peer.requests()}
        elif operation == Operation.PEER_SOURCE:
            return self.peer.claim(payload)
        elif operation == Operation.PEER_TARGET:
            return self.peer.approve(str(payload["target"]), payload["owner"])
        else:
            self.peer.reject(payload["session"])
        return {}

    def execute(self, operation, payload, *, command=None):
        if operation.value.startswith("peer."):
            return self.execute_peer(operation, payload)
        if operation == Operation.EVENTS_ACK:
            self.events.acknowledge(payload["ids"])
            return {}
        if operation == Operation.RESOURCE_ASSESS:
            return self.assess(payload)
        if operation == Operation.CAPABILITIES:
            return self.capabilities()
        if operation == Operation.STATUS:
            return self.report()
        if operation == Operation.MAINTENANCE:
            value = payload["enabled"]
            self.state["maintenance"] = value
            self.save()
            return {"maintenance": value}
        if operation == Operation.TASK_START:
            return self.start(payload)
        if operation == Operation.TASK_STOP:
            return self.stop(payload["task_id"])
        if operation == Operation.TASK_ACK:
            for task_id in payload["ids"]:
                status = self.status(task_id)
                if status.state in ACTIVE_STATES:
                    raise SlotPending(reason="task.cleanup_pending", task_id=task_id)
                status = self.stop(task_id)
                if status.state in ACTIVE_STATES:
                    raise SlotPending(reason="task.cleanup_pending", task_id=task_id)
                if task_id not in self.state["terminal_tasks"]:
                    self.slot("runtime").acknowledge(task_id)
                task = self.state["tasks"].pop(task_id, None)
                if self.peer and task and FEATURE in task.get("extensions", {}):
                    self.peer.forget(task_id)
                self.save()
            return {}
        if operation == Operation.TASK_STATUS:
            return self.status(payload["task_id"])
        if operation == Operation.TASK_EXTEND:
            expires_at = payload["expires_at"]
            result = self.slot("runtime").extend(payload["task_id"], expires_at)
            if payload["task_id"] in self.state["tasks"]:
                self.state["tasks"][payload["task_id"]]["expires_at"] = expires_at.isoformat()
                self.save()
            return result
        if operation == Operation.TASK_LOGS:
            tail = payload.get("tail", 200)
            return {"logs": self.slot("runtime").logs(payload["task_id"], tail)}
        if operation == Operation.TASK_KEYS:
            keys = payload["keys"]
            self.slot("runtime").set_authorized_keys(payload["task_id"], keys)
            if payload["task_id"] in self.state["tasks"]:
                self.state["tasks"][payload["task_id"]]["identity"]["ssh_keys"] = keys
                self.save()
            return {}
        if operation == Operation.STORAGE_PREPARE:
            return self.slot("storage").create(payload["owner"], payload["request"])
        if operation == Operation.STORAGE_RESIZE:
            return self.slot("storage").resize(
                payload["volume_id"], payload["owner"], payload["size_gib"],
                pool=payload.get("pool"), resize_id=payload.get("resize_id"),
            )
        if operation == Operation.STORAGE_DELETE:
            self.slot("storage").delete(payload["volume_id"], payload["owner"])
            return {}
        if operation == Operation.STORAGE_USAGE:
            return self.slot("storage").usage(payload["volume_id"], payload["owner"])
        if operation == Operation.STORAGE_DISCARD_UNBOUND:
            discarded = self.slot("storage").discard_unbound(
                payload["volume_id"], payload["owner"], allow_missing=payload.get("allow_missing") is True
            )
            return {"discarded": discarded}
        if operation == Operation.STORAGE_COPY:
            return self.slot("storage").copy(
                payload["volume_id"], payload["owner"], payload["destination"]
            )
        if operation == Operation.IMAGE_SAVE:
            return self.save_image(payload, command)
        if operation == Operation.IMAGE_BUILD:
            spec = payload
            original = spec.model_dump(mode="json")
            previous = self.state["build_results"].get(spec.id)
            if previous:
                if previous["spec"] != original:
                    raise SlotError("build.conflict", build_id=spec.id)
                self.release_build_result(spec.id)
                return BuildResult.model_validate(previous["result"])
            if any(image.node_id != self.node_id for image in spec.images):
                raise SlotError("image.wrong_node")
            with self.lock:
                self.state["builds"][spec.id] = {"owner": spec.owner}
                self.save()
            if spec.images:
                spec.images = self.slot("registry").build_images(spec.owner, spec.images, spec.id)
            result = self.slot("build").build(spec)
            if result.state in {"completed", "failed"}:
                if result.state == "completed" and result.image:
                    try:
                        result.image = (
                            self.slot("registry")
                            .store(result.image, spec.owner, spec.id)
                            .model_copy(update={"credentials": {}})
                        )
                    except SlotPending:
                        raise
                    except SlotError as exc:
                        result.state, result.image = "failed", None
                        result.error = exc.message
                self.release_build_access(spec.id)
                with self.lock:
                    self.state["build_results"][spec.id] = {
                        "spec": original,
                        "result": result.model_dump(mode="json"),
                    }
                    self.state["build_cleanup"][spec.id] = True
                    self.save()
                self.release_build_result(spec.id)
            return result
        if operation == Operation.BUILD_CANCEL:
            build_id = payload["build_id"]
            if build_id in self.state["build_results"]:
                return {}
            self.slot("build").cancel(build_id)
            self.release_build_access(build_id)
            return {}
        if operation == Operation.IMAGE_DELETE:
            self.slot("registry").delete(payload["image_id"], payload["owner"])
            return {}
        if operation == Operation.IMAGE_EXPORT:
            self.require_feature("image_sync")
            stream_id = payload.get("stream_id") or uuid4().hex
            size = self.streams.receive(
                stream_id, self.slot("registry").export_image(payload["image_id"], payload["owner"])
            )
            return {"stream_id": stream_id, "size_bytes": size}
        if operation == Operation.IMAGE_IMPORT:
            self.require_feature("image_sync")
            if payload["architecture"] != self.architecture:
                raise SlotError("image.architecture_mismatch")
            registry = self.slot("registry")
            arguments = payload["image_id"], payload["owner"], payload["architecture"]
            stream_id = payload["stream_id"]
            if payload.get("resume_only") and not self.streams.exists(stream_id):
                try:
                    existing = registry.get(*arguments[:2])
                except SlotError as exc:
                    if exc.message.code == "image.unavailable":
                        return {"needs_archive": True}
                    raise
                if existing.architecture != arguments[2]:
                    raise SlotError("image.architecture_mismatch")
                return existing.model_copy(update={"credentials": {}})
            if hasattr(registry, "import_archive"):
                with self.streams.hold(stream_id):
                    result = registry.import_archive(*arguments, self.streams.path(stream_id))
            else:
                result = registry.import_image(*arguments, self.streams.send(stream_id))
            return result.model_copy(update={"credentials": {}})
        if operation == Operation.DATASETS_LIST:
            self.require_feature("public_datasets")
            return {"entries": self.dataset_service().list(payload.get("path", ""))}
        if operation == Operation.DATASETS_MANIFEST:
            self.require_feature("dataset_sync")
            stream_id = uuid4().hex
            manifest = self.dataset_service().manifest(payload.get("paths", []))
            size = self.streams.receive(stream_id, [self.dataset_service().encode_manifest(manifest)])
            return {"stream_id": stream_id, "size_bytes": size}
        if operation == Operation.DATASETS_DOWNLOAD:
            self.require_feature("public_datasets")
            path = self.dataset_service().resolve(payload["path"])
            stream_id = uuid4().hex
            if not path.is_file():
                raise SlotError("datasets.item_unavailable")
            try:
                size = self.streams.file_source(stream_id, path)
            except FileNotFoundError:
                raise SlotError("datasets.item_unavailable") from None
            return {"stream_id": stream_id, "size_bytes": size, "filename": path.name}
        if operation == Operation.DATASETS_EXPORT:
            self.require_feature("dataset_sync")
            stream_id = uuid4().hex
            path = self.dataset_service().resolve(payload["path"])
            try:
                details = path.stat()
            except FileNotFoundError:
                raise SlotError("datasets.source_changed") from None
            if not path.is_file() or details.st_size != payload["size_bytes"] or details.st_mtime != payload["modified"]:
                raise SlotError("datasets.source_changed")
            size = self.streams.file_source(stream_id, path, payload.get("offset", 0))
            return {"stream_id": stream_id, "size_bytes": size}
        if operation == Operation.DATASETS_IMPORT:
            self.require_feature("dataset_sync")
            service, identifier = self.dataset_service(), payload["session_id"]
            action = payload["action"]
            if action == "prepare":
                with self.streams.path(payload["stream_id"]).open("rb") as source:
                    return service.begin(identifier, source, payload.get("paths", []))
            if action == "file":
                result = service.prepare_file(identifier, payload["path"])
                if result["complete"]:
                    return result
                stream_id = identifier + "-" + uuid4().hex
                self.streams.file_receiver(stream_id, {"session_id": identifier, "path": payload["path"],
                                                       "offset": result["offset"]})
                return {**result, "stream_id": stream_id}
            if action == "verify":
                return {"verified": service.verify_file(identifier, payload["path"])}
            service.finish(identifier)
            return {}
        if operation == Operation.CLEANUP:
            for item in payload.get("volumes", []):
                self.slot("storage").delete(item["id"], item["owner"])
            for item in payload.get("images", []):
                self.slot("registry").delete(item["id"], item["owner"])
            for stream_id in payload.get("streams", []):
                self.operations.discard_stream(stream_id)
            for identifier in payload.get("dataset_sessions", []):
                self.dataset_service().cleanup(identifier)
            return {}
        raise SlotError("command.unsupported", operation=operation.value)
