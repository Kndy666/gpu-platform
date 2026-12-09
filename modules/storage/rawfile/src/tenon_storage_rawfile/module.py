"""Node-owned Rawfile volumes and resumable copies between PVCs."""

import hashlib
import json
import os
import subprocess
from decimal import Decimal
from pathlib import Path

from tenon_contracts.assessment import ResourceAssessment
from tenon_contracts.handoffs import Volume, VolumeRequest, VolumeUsage
from tenon_contracts.module import ModuleDescriptor, SlotError, SlotPending
from tenon_contracts.resources import ResourceDefinition, ResourceUsage, StoragePoolUsage
from tenon_contracts.slots.storage import Storage
from tenon_contracts.texts import LocalizedText, Message
from .options import Options

COPY_SCRIPT = """set -eu
source=${1:-/source}
destination=${2:-/destination}
if command -v mountpoint >/dev/null 2>&1 && mountpoint -q "$source"; then
  needed=$(df -B1 --output=used "$source" | tail -n 1 | tr -d ' ')
else
  needed=$(du -sx --block-size=1 "$source" | cut -f1)
fi
available=$(df -B1 --output=avail "$destination" | tail -n 1 | tr -d ' ')
[ "$needed" -lt "$available" ] || exit 72
cp -a --sparse=auto "$source/." "$destination/"
sync -f "$destination"
"""



class Module(Storage):
    @classmethod
    def check_host(cls, context):
        from .install import check_host

        return check_host(context)

    @classmethod
    def install(cls, context):
        from .install import install

        install(context)

    @classmethod
    def uninstall(cls, context):
        from .install import uninstall

        uninstall(context)

    @classmethod
    def compose(cls, context):
        from .install import compose

        return compose(context)

    options_model = Options
    descriptor = ModuleDescriptor(
        parameters=Options.model_json_schema(),
        name="rawfile",
        slot="storage",
        version="0.4.0",
        side="node",
        requires={"runtime": {"k3s"}},
        provides={"volume": {"kubernetes-pvc"}},
        texts={
            "storage.volume_unavailable": LocalizedText(
                en="The requested volume is unavailable.", zh_hans="所请求的存储卷不可用。",
            ),
            "storage.volume_conflict": LocalizedText(
                en="The volume already exists with a different specification.",
                zh_hans="存储卷已存在，但规格与本次请求不同。",
            ),
            "storage.invalid_size": LocalizedText(
                en="The volume size must be greater than zero.", zh_hans="存储卷容量必须大于零。",
            ),
            "storage.capacity_unavailable": LocalizedText(
                en="There is not enough available space for this volume.", zh_hans="可用空间不足，无法分配此存储卷。",
            ),
            "storage.copy_same_volume": LocalizedText(
                en="Choose a different destination volume.", zh_hans="请选择不同的目标卷。",
            ),
            "storage.copy_conflict": LocalizedText(
                en="The destination volume already contains a different copy.", zh_hans="目标卷已包含其他副本。",
            ),
            "storage.copy_failed": LocalizedText(
                en="The volume copy failed.", zh_hans="存储卷复制失败。",
            ),
            "storage.resize_insufficient_space": LocalizedText(
                en="The existing data does not fit in the requested volume capacity.",
                zh_hans="现有数据超出目标存储卷的容量。",
            ),
            "storage.resize_pending": LocalizedText(
                en="The home volume is being resized. Wait for resizing to finish.",
                zh_hans="个人卷正在调整容量，请等待操作完成。",
            ),
            "storage.resize_cleanup_pending": LocalizedText(
                en="Waiting for storage cleanup to finish.", zh_hans="正在等待存储清理完成。",
            ),
        },
        resources=[
            ResourceDefinition(key="storage", unit="GiB", accounting="volume", requestable=False,
                               label=LocalizedText(en="Storage", zh_hans="存储")),
            ResourceDefinition(key="home_storage", unit="GiB", accounting="volume", volume_kind="home",
                               integral=True, minimum=Decimal(1), label=LocalizedText(en="Home volume", zh_hans="个人卷")),
            ResourceDefinition(key="work_storage", unit="GiB", accounting="volume", volume_kind="work",
                               integral=True, minimum=Decimal(1), label=LocalizedText(en="Work volume", zh_hans="工作卷")),
        ],
    )

    def __init__(self, context, run=subprocess.run):
        super().__init__(context)
        self.run = run
        self.root = context.state_directory / "volumes"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.namespace = context.options.get("namespace", "tenon-workloads")

    def command(self, *args, data=None):
        result = self.run(
            ["k3s", "kubectl", "-n", self.namespace, *args],
            input=json.dumps(data) if data is not None else None,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        return json.loads(result.stdout) if result.stdout.strip() else None

    def path(self, volume_id):
        return self.root / (hashlib.sha256(volume_id.encode()).hexdigest() + ".json")

    def persist(self, volume):
        path = self.path(volume.id)
        temporary = path.with_suffix(".tmp")
        try:
            temporary.write_text(volume.model_dump_json())
            temporary.chmod(0o600)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def get(self, volume_id, owner):
        try:
            volume = Volume.model_validate_json(self.path(volume_id).read_text())
        except FileNotFoundError:
            raise SlotError("storage.volume_unavailable") from None
        if volume.owner != owner:
            raise SlotError("storage.volume_unavailable")
        return volume

    def claim(self, volume):
        return self.owned_claim(volume.location, volume.id, volume.owner)

    def owned_claim(self, location, volume_id, owner):
        claim = self.command("get", "pvc", location, "--ignore-not-found", "-o", "json")
        if claim and (
            claim["metadata"].get("annotations", {}).get("tenon.dev/owner") != owner
            or claim["metadata"].get("annotations", {}).get("tenon.dev/volume") != volume_id
        ):
            raise PermissionError("storage.claim_owner_mismatch")
        return claim

    def mounted(self, location):
        pods = self.command("get", "pods", "-o", "json")["items"]
        return any(
            v.get("persistentVolumeClaim", {}).get("claimName") == location
            for pod in pods
            if pod.get("status", {}).get("phase") not in {"Succeeded", "Failed"}
            for v in pod.get("spec", {}).get("volumes", [])
        )

    def accounted_volumes(self):
        volumes = [Volume.model_validate_json(path.read_text()) for path in self.root.glob("*.json")]
        transitions = [volume.metadata["resize_transition"] for volume in volumes if volume.metadata.get("resize_transition")]
        duplicates = {transition["destination_id"] for transition in transitions}
        return [volume for volume in volumes if volume.id not in duplicates] + [
            Volume.model_validate(transition["source"]) for transition in transitions]

    def pool_availability(self, existing):
        pools = self.context.options.get("pools", [])
        available = {}
        for pool in pools:
            stats = os.statvfs(pool["path"])
            capacity = Decimal(stats.f_blocks * stats.f_frsize) / 2**30
            free = Decimal(stats.f_bavail * stats.f_frsize) / 2**30
            reserve = capacity * Decimal(str(pool.get("buffer_percent", 5))) / 100
            allocated = sum((volume.size_gib for volume in existing
                             if volume.metadata.get("storage_class") == pool["storage_class"]), Decimal(0))
            available[pool["storage_class"]] = max(Decimal(0), min(free, capacity - allocated) - reserve)
        return available

    def assess(self, intent):
        existing = self.accounted_volumes()
        available = self.pool_availability(existing)
        quantities = {"storage": sum((volume.size_gib for volume in intent.volumes), Decimal(0))} if intent.volumes else {}
        for kind in ("home", "work"):
            if intent.volumes:
                quantities[kind + "_storage"] = sum((volume.size_gib for volume in intent.volumes if volume.kind == kind), Decimal(0))
        by_id = {volume.id: volume for volume in (
            Volume.model_validate_json(path.read_text()) for path in self.root.glob("*.json"))}
        resize_sources = {
            volume.id.rsplit(":resize:", 1)[0] for volume in by_id.values()
            if volume.owner == intent.owner and ":resize:" in volume.id
        }
        seen = set()
        for requested in sorted(intent.volumes, key=lambda volume: volume.size_gib, reverse=True):
            if requested.id in seen or requested.size_gib <= 0:
                return ResourceAssessment(feasible=False, quantities=quantities, reason=Message(code="storage.invalid_request"))
            seen.add(requested.id)
            prior = by_id.get(requested.id)
            if prior and prior.owner != intent.owner:
                return ResourceAssessment(feasible=False, reason=Message(code="storage.owner_mismatch"))
            if prior and (prior.id in resize_sources or prior.metadata.get("resize_transition")
                          or prior.metadata.get("resize_copy")):
                return ResourceAssessment(feasible=False, reason=Message(code="storage.resize_pending"))
            if prior and requested.size_gib >= prior.size_gib:
                required = requested.size_gib - prior.size_gib
                eligible = [prior.metadata.get("storage_class")]
            else:
                required = requested.size_gib
                eligible = list(available)
            if required == 0:
                continue
            candidates = [key for key in eligible if available.get(key, 0) >= required]
            if not candidates:
                return ResourceAssessment(feasible=False, quantities=quantities, reason=Message(code="storage.capacity_unavailable"))
            selected = max(candidates, key=lambda key: available[key])
            available[selected] -= required
        return ResourceAssessment(feasible=True, quantities=quantities)

    def create(self, owner, request, *, pool=None):
        if request.size_gib <= 0:
            raise SlotError("storage.invalid_size")
        path = self.path(request.id)
        if path.exists():
            volume = self.get(request.id, owner)
            if volume.metadata.get("resize_transition") or volume.metadata.get("resize_copy"):
                raise SlotPending(reason="storage.resize_pending")
            if volume.size_gib != request.size_gib or volume.mount_path != request.mount_path:
                raise SlotError("storage.volume_conflict")
        else:
            pools = self.context.options.get("pools", [])
            storage_class = self.context.options.get("storage_class", "rawfile")
            if pools:
                classes = {entry["storage_class"] for entry in pools if pool is None or entry["name"] == pool}
                eligible = [(capacity, name) for name, capacity in self.pool_availability(self.accounted_volumes()).items()
                            if name in classes and capacity >= request.size_gib]
                if not eligible:
                    raise SlotError("storage.capacity_unavailable")
                storage_class = max(eligible)[1]
            volume = Volume(
                id=request.id,
                owner=owner,
                node_id=self.context.node_id,
                size_gib=request.size_gib,
                location="volume-" + path.stem[:32],
                mount_path=request.mount_path,
                form="kubernetes-pvc",
                metadata={"storage_class": storage_class, "kind": request.kind},
            )
        claim = self.claim(volume)
        if claim is None and path.exists():
            raise FileNotFoundError("storage.claim_missing")
        if claim is None:
            self.command(
                "create",
                "-f",
                "-",
                "-o",
                "json",
                data={
                    "apiVersion": "v1",
                    "kind": "PersistentVolumeClaim",
                    "metadata": {
                        "name": volume.location,
                        "annotations": {"tenon.dev/owner": owner, "tenon.dev/volume": request.id},
                    },
                    "spec": {
                        "accessModes": ["ReadWriteOnce"],
                        "storageClassName": volume.metadata["storage_class"],
                        "resources": {"requests": {"storage": f"{request.size_gib}Gi"}},
                    },
                },
            )
        self.persist(volume)
        return volume

    def delete_claim(self, volume, before_delete):
        claim = self.claim(volume)
        if claim is None:
            return
        if self.mounted(volume.location):
            raise SlotPending(reason="storage.volume_busy")
        persistent_volume = claim.get("spec", {}).get("volumeName")
        if persistent_volume:
            volume.metadata.update(deleting_pv=persistent_volume, deleting_claim_uid=claim["metadata"]["uid"])
            before_delete(volume)
        if not claim["metadata"].get("deletionTimestamp"):
            self.remove_claim(volume.location, {"uid": claim["metadata"]["uid"]})

    def remove_claim(self, location, preconditions):
        self.command(
            "delete",
            "--raw",
            f"/api/v1/namespaces/{self.namespace}/persistentvolumeclaims/{location}",
            "-f",
            "-",
            data={
                "apiVersion": "v1",
                "kind": "DeleteOptions",
                "preconditions": preconditions,
            },
        )

    def released(self, volume):
        if self.claim(volume) is not None:
            return False
        name = volume.metadata.get("deleting_pv")
        if name:
            pv = self.command("get", "pv", name, "--ignore-not-found", "-o", "json")
            if pv and pv.get("spec", {}).get("claimRef", {}).get("uid") == volume.metadata.get("deleting_claim_uid"):
                return False
        return True

    def delete(self, volume_id, owner):
        if not self.path(volume_id).exists():
            return
        volume = self.get(volume_id, owner)
        if volume.metadata.get("resize_transition") or volume.metadata.get("resize_copy"):
            raise SlotPending(reason="storage.resize_pending")
        self.delete_claim(volume, self.persist)
        if not self.released(volume):
            raise SlotPending(reason="storage.deletion_pending")
        self.path(volume_id).unlink()

    def has_backing(self, location, uid):
        for pv in self.command("get", "pv", "-o", "json")["items"]:
            reference = pv.get("spec", {}).get("claimRef") or {}
            if (uid is not None and reference.get("uid") == uid) or (
                reference.get("name") == location and reference.get("namespace") == self.namespace
            ):
                return True
        if uid is None:
            return False
        # Rawfile uses the CSI volume ID as the pool directory name.
        pools = self.context.options.get("pools", [])
        if not pools:
            return True
        root_device = Path("/").stat().st_dev
        for pool in pools:
            path = Path(pool["path"])
            if path.stat().st_dev == root_device:
                raise SlotPending(reason="storage.pool_unavailable")
            try:
                (path / f"pvc-{uid}").lstat()
            except FileNotFoundError:
                continue
            return True
        return False

    def discard_unbound(self, volume_id, owner, *, allow_missing=False):
        path = self.path(volume_id)
        volume = self.get(volume_id, owner) if path.exists() else None
        location = volume.location if volume else "volume-" + path.stem[:32]
        claim = self.owned_claim(location, volume_id, owner)
        if volume and any(volume.metadata.get(key) for key in ("resize_transition", "resize_copy", "deleting_pv", "copy_complete")):
            return False
        if claim is None:
            uid = volume.metadata.get("discarding_claim_uid") if volume else None
            if (uid is None and (volume is not None or not allow_missing)) or self.has_backing(location, uid):
                return False
            path.unlink(missing_ok=True)
            return True

        metadata, spec = claim["metadata"], claim["spec"]
        uid = metadata["uid"]
        status = claim.get("status", {})
        phase = status.get("phase")
        annotations = metadata.get("annotations", {})
        if (spec.get("volumeName") or status.get("capacity") or phase in {"Bound", "Lost"}
                or {"pv.kubernetes.io/bind-completed", "pv.kubernetes.io/bound-by-controller"} & annotations.keys()):
            return False
        storage_class = self.command("get", "storageclass", spec["storageClassName"], "-o", "json")
        if (storage_class.get("volumeBindingMode") != "WaitForFirstConsumer"
                or storage_class.get("provisioner") != "rawfile.csi.openebs.io"
                or self.has_backing(location, uid)):
            return False
        if phase != "Pending" or "volume.kubernetes.io/selected-node" in annotations or self.mounted(location):
            raise SlotPending(reason="storage.provisioning_pending")
        if volume:
            volume.metadata["discarding_claim_uid"] = uid
            self.persist(volume)
        if not metadata.get("deletionTimestamp"):
            self.remove_claim(location, {"uid": uid, "resourceVersion": metadata["resourceVersion"]})
        if self.owned_claim(location, volume_id, owner) is not None:
            raise SlotPending(reason="storage.deletion_pending")
        if self.has_backing(location, uid):
            return False
        path.unlink(missing_ok=True)
        return True

    def resize(self, volume_id, owner, size_gib, *, pool=None, resize_id=None):
        volume = self.get(volume_id, owner)
        if size_gib <= 0:
            raise SlotError("storage.invalid_size")
        if volume.metadata.get("resize_transition"):
            try:
                volume = self.finish_resize(volume)
            except (OSError, subprocess.SubprocessError) as exc:
                raise SlotPending(reason="storage.resize_cleanup_pending") from exc
        if failure := volume.metadata.get("resize_failure"):
            if resize_id and failure["id"] == resize_id:
                raise SlotError(failure["code"], **failure["parameters"])
        if size_gib == volume.size_gib:
            return volume
        if size_gib > volume.size_gib:
            if volume.metadata.get("resize_copy"):
                raise SlotPending(reason="storage.resize_pending")
            return self.expand(volume, size_gib)
        try:
            return self.shrink(volume, size_gib, pool, resize_id)
        except (OSError, subprocess.SubprocessError) as exc:
            raise SlotPending(reason="storage.resize_cleanup_pending") from exc

    def expand(self, volume, size_gib):
        try:
            claim = self.claim(volume)
        except (ConnectionError, subprocess.SubprocessError) as exc:
            raise SlotPending(reason="storage.resize_pending") from exc
        if claim is None:
            raise FileNotFoundError("storage.claim_missing")
        # The driver can expand a mounted filesystem. Persist the new size once
        # Kubernetes accepts the PVC request so retries reserve the same capacity.
        requested_size = f"{size_gib}Gi"
        try:
            if claim["spec"]["resources"]["requests"]["storage"] != requested_size:
                try:
                    self.command(
                        "patch", "pvc", volume.location, "--type=merge", "-p",
                        json.dumps({
                            "metadata": {"resourceVersion": claim["metadata"]["resourceVersion"]},
                            "spec": {"resources": {"requests": {"storage": requested_size}}},
                        }), "-o", "json",
                    )
                except subprocess.CalledProcessError:
                    try:
                        current = self.claim(volume)
                    except subprocess.SubprocessError as exc:
                        raise SlotPending(reason="storage.resize_pending") from exc
                    if current is None or current["spec"]["resources"]["requests"]["storage"] != requested_size:
                        raise
            volume.size_gib = size_gib
            volume.metadata.pop("resize_failure", None)
            self.persist(volume)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SlotPending(reason="storage.resize_pending") from exc
        return volume

    def shrink(self, volume, size_gib, pool, resize_id):
        destination = VolumeRequest(
            id=volume.id + ":resize:" + str(size_gib),
            size_gib=size_gib,
            kind=volume.metadata["kind"],
            mount_path=volume.mount_path,
        )
        intent = volume.metadata.get("resize_copy")
        if intent and (intent["destination_id"] != destination.id or intent["id"] != resize_id):
            raise SlotPending(reason="storage.resize_pending")
        if intent is None:
            if self.mounted(volume.location):
                raise SlotPending(reason="storage.volume_busy")
            intent = {"id": resize_id, "destination_id": destination.id}
            volume.metadata["resize_copy"] = intent
            volume.metadata.pop("resize_failure", None)
            self.persist(volume)
        if "error" not in intent:
            try:
                copied = self.copy(volume.id, volume.owner, destination, pool=pool, shrinking=True)
            except SlotPending:
                raise
            except SlotError as exc:
                error = exc.message
            except (OSError, subprocess.SubprocessError):
                error = Message(code="storage.copy_failed")
            else:
                self.remove_copy_job(volume, destination.id)
                replacement = copied.model_copy(update={"id": volume.id, "metadata": {
                    **copied.metadata, "resize_transition": {
                        "source": volume.model_dump(mode="json"), "destination_id": copied.id,
                    },
                }})
                self.persist(replacement)
                return self.finish_resize(replacement)
            intent["error"] = error.model_dump(mode="json")
            self.persist(volume)
        self.abort_shrink(volume, destination, intent["error"], resize_id)

    def abort_shrink(self, volume, destination, error, resize_id):
        self.remove_copy_job(volume, destination.id)
        path = self.path(destination.id)
        if path.exists():
            self.delete(destination.id, volume.owner)
        else:
            # PVC creation may have reached Kubernetes before its reply or
            # the local handoff was written. Use its deterministic name.
            location = "volume-" + path.stem[:32]
            claim = self.owned_claim(location, destination.id, volume.owner)
            if claim is not None:
                self.persist(Volume(
                    id=destination.id, owner=volume.owner, node_id=volume.node_id, form=volume.form,
                    location=location, size_gib=destination.size_gib, mount_path=destination.mount_path,
                    metadata={"storage_class": claim["spec"]["storageClassName"], "kind": destination.kind},
                ))
                self.delete(destination.id, volume.owner)
        volume.metadata.pop("resize_copy")
        if resize_id:
            volume.metadata["resize_failure"] = {"id": resize_id, **error}
        self.persist(volume)
        raise SlotError(error["code"], **error["parameters"])

    def finish_resize(self, replacement):
        transition = replacement.metadata["resize_transition"]
        source = Volume.model_validate(transition["source"])
        claim = self.command("get", "pvc", replacement.location, "--ignore-not-found", "-o", "json")
        if claim is None:
            raise FileNotFoundError("storage.resize_target_missing")
        annotations = claim["metadata"].get("annotations", {})
        if annotations.get("tenon.dev/owner") != replacement.owner or annotations.get("tenon.dev/volume") not in {replacement.id, transition["destination_id"]}:
            raise PermissionError("storage.claim_owner_mismatch")
        self.command("annotate", "pvc", replacement.location, "tenon.dev/volume=" + replacement.id, "--overwrite", "-o", "json")
        def before_delete(volume):
            transition["source"] = volume.model_dump(mode="json")
            self.persist(replacement)

        self.delete_claim(source, before_delete)
        if not self.released(source):
            raise SlotPending(reason="storage.resize_cleanup_pending")
        self.path(transition["destination_id"]).unlink(missing_ok=True)
        replacement.metadata.pop("resize_transition")
        self.persist(replacement)
        return replacement

    def copy_job(self, source, destination_id):
        name = "copy-" + hashlib.sha256((source.id + "\0" + destination_id).encode()).hexdigest()[:32]
        job = self.command("get", "job", name, "--ignore-not-found", "-o", "json")
        if job and job["metadata"].get("annotations", {}).get("tenon.dev/owner") != source.owner:
            raise PermissionError("storage.copy_owner_mismatch")
        return name, job

    def remove_copy_job(self, source, destination_id):
        name, job = self.copy_job(source, destination_id)
        if job is None:
            return
        metadata = job["metadata"]
        if not metadata.get("deletionTimestamp"):
            self.command(
                "delete", "--raw", f"/apis/batch/v1/namespaces/{self.namespace}/jobs/{name}", "-f", "-",
                data={"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground",
                      "preconditions": {"uid": metadata["uid"]}},
            )
        if self.copy_job(source, destination_id)[1] is not None:
            raise SlotPending(reason="storage.resize_cleanup_pending")

    def copy_failure(self, job):
        uid = job["metadata"]["uid"]
        pods = self.command("get", "pods", "-l", f"batch.kubernetes.io/controller-uid={uid}", "-o", "json")
        for pod in pods["items"]:
            for container in pod.get("status", {}).get("containerStatuses", []):
                if container["name"] == "copy" and container.get("state", {}).get("terminated", {}).get("exitCode") == 72:
                    return "storage.resize_insufficient_space"
        return "storage.copy_failed"

    def copy(self, volume_id, owner, destination, *, pool=None, shrinking=False):
        source = self.get(volume_id, owner)
        if source.id == destination.id:
            raise SlotError("storage.copy_same_volume")
        # Once a Job exists its own pod can be mounting the source. Poll it
        # without treating the copy's mount as a competing workload.
        name, job = self.copy_job(source, destination.id)
        status = job.get("status", {}) if job else {}
        if status.get("failed") and not status.get("succeeded"):
            raise SlotError(self.copy_failure(job) if shrinking else "storage.copy_failed")
        if job is None and self.mounted(source.location):
            raise SlotPending(reason="storage.volume_busy")
        target = self.create(owner, destination, pool=pool)
        if target.metadata.get("copy_complete"):
            if target.metadata.get("copy_source") != source.id:
                raise SlotError("storage.copy_conflict")
            return target
        if job:
            if status.get("succeeded"):
                target.metadata.update(copy_source=source.id, copy_complete=True)
                self.persist(target)
                return target
        else:
            self.command(
                "create",
                "-f",
                "-",
                "-o",
                "json",
                data={
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "metadata": {"name": name, "annotations": {"tenon.dev/owner": owner}},
                    "spec": {
                        "backoffLimit": 0,
                        "ttlSecondsAfterFinished": 86400,
                        "activeDeadlineSeconds": 86400,
                        "template": {
                            "spec": {
                                "automountServiceAccountToken": False,
                                "restartPolicy": "Never",
                                "securityContext": {
                                    "runAsUser": 0,
                                    "runAsGroup": 0,
                                    "seccompProfile": {"type": "RuntimeDefault"},
                                },
                                "containers": [
                                    {
                                        "name": "copy",
                                        "image": self.context.options.get(
                                            "copy_image", "debian:bookworm-slim"
                                        ),
                                        "command": ["/bin/sh", "-c", COPY_SCRIPT],
                                        "resources": {
                                            "requests": {"cpu": "100m", "memory": "128Mi"},
                                            "limits": {"cpu": "2", "memory": "2Gi"},
                                        },
                                        "volumeMounts": [
                                            {"name": "source", "mountPath": "/source", "readOnly": True},
                                            {"name": "destination", "mountPath": "/destination"},
                                        ],
                                    }
                                ],
                                "volumes": [
                                    {
                                        "name": "source",
                                        "persistentVolumeClaim": {
                                            "claimName": source.location,
                                            "readOnly": True,
                                        },
                                    },
                                    {
                                        "name": "destination",
                                        "persistentVolumeClaim": {"claimName": target.location},
                                    },
                                ],
                            }
                        },
                    },
                },
            )
        raise SlotPending(reason="storage.copy_pending")

    @staticmethod
    def _parse_ext4_usage(output):
        values = {}
        keys = ("Block count", "Free blocks", "Reserved block count", "Overhead clusters", "Block size", "Cluster size")
        for line in output.splitlines():
            for key in keys:
                prefix = key + ":"
                if line.startswith(prefix):
                    try:
                        values[key] = int(line.split(":", 1)[1].strip())
                    except ValueError:
                        return None
                    break
        block_count = values.get("Block count")
        free_blocks = values.get("Free blocks")
        block_size = values.get("Block size")
        if not block_count or free_blocks is None or not block_size or block_count <= 0 or block_size <= 0:
            return None
        cluster_size = values.get("Cluster size") or block_size
        overhead_bytes = max(0, values.get("Overhead clusters", 0)) * cluster_size
        capacity_bytes = max(0, block_count * block_size - overhead_bytes)
        free_bytes = max(0, free_blocks) * block_size
        used_bytes = max(0, capacity_bytes - free_bytes)
        reserved_blocks = max(0, values.get("Reserved block count", 0))
        available_bytes = max(0, (free_blocks - reserved_blocks) * block_size)
        return used_bytes, capacity_bytes, available_bytes

    def usage(self, volume_id, owner):
        volume = self.get(volume_id, owner)
        claim = self.claim(volume)
        if claim is None:
            return VolumeUsage(provisioned=False, mounted=False)
        mounted = self.mounted(volume.location)
        uid = claim.get("metadata", {}).get("uid")
        pv_name = claim.get("spec", {}).get("volumeName") or (f"pvc-{uid}" if uid else "")
        if not pv_name:
            return VolumeUsage(provisioned=False, mounted=mounted)
        pools = self.context.options.get("pools", [])
        preferred = [pool for pool in pools if pool["storage_class"] == volume.metadata.get("storage_class")]
        ordered = preferred + [pool for pool in pools if pool not in preferred]
        image = next(
            (Path(pool["path"]) / pv_name / "disk.img" for pool in ordered if (Path(pool["path"]) / pv_name / "disk.img").is_file()),
            None,
        )
        if image is None:
            return VolumeUsage(provisioned=False, mounted=mounted)
        try:
            result = self.run(
                ["dumpe2fs", "-h", str(image)],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
        except (subprocess.SubprocessError, OSError):
            return VolumeUsage(provisioned=True, mounted=mounted)
        parsed = self._parse_ext4_usage(result.stdout)
        if parsed is None:
            return VolumeUsage(provisioned=True, mounted=mounted)
        used_bytes, capacity_bytes, available_bytes = parsed
        return VolumeUsage(
            used_bytes=used_bytes,
            capacity_bytes=capacity_bytes,
            available_bytes=available_bytes,
            provisioned=True,
            mounted=mounted,
        )

    def resources(self):
        volumes = self.accounted_volumes()
        used = {"storage": sum((volume.size_gib for volume in volumes), Decimal(0))}
        for kind in ("home", "work"):
            used[kind + "_storage"] = sum((volume.size_gib for volume in volumes if volume.metadata.get("kind") == kind), Decimal(0))
        available = sum(self.pool_availability(volumes).values(), Decimal(0))
        total = used["storage"] + available
        pools = []
        for pool in self.context.options.get("pools", []):
            stats = os.statvfs(pool["path"])
            reserved = sum((volume.size_gib for volume in volumes
                            if volume.metadata.get("storage_class") == pool["storage_class"]), Decimal(0))
            pools.append(StoragePoolUsage(
                name=pool["name"], capacity_gib=Decimal(stats.f_blocks * stats.f_frsize) / 2**30,
                free_gib=Decimal(stats.f_bavail * stats.f_frsize) / 2**30, reserved_gib=reserved,
                buffer_percent=pool.get("buffer_percent", 5), metadata={"storage_class": pool["storage_class"]}))
        return ResourceUsage(total={key: total if key == "storage" else used[key] + available for key in used}, used=used, pools=pools)
