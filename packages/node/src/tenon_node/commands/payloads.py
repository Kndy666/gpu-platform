"""Validate wire payloads before executing commands or recording bulk work."""

from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, Field, TypeAdapter
from typing_extensions import NotRequired, TypedDict

from tenon_contracts.assessment import ResourceIntent
from tenon_contracts.handoffs import VolumeRequest
from tenon_contracts.messages import Operation, TaskSpec
from tenon_contracts.peer_ssh import PeerLease, PeerRequest
from tenon_contracts.resources import Quantity
from tenon_contracts.slots.build import BuildSpec

from ..datasets import relative_path


Identifier = Annotated[str, Field(min_length=1)]
StreamID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
DatasetSessionID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,95}$")]
Size = Annotated[int, Field(strict=True, ge=0)]
Boolean = Annotated[bool, Field(strict=True)]


def validate_dataset_path(value: str) -> str:
    relative_path(value)
    return value


RelativePath = Annotated[str, AfterValidator(validate_dataset_path)]


class Identifiers(TypedDict):
    ids: list[Identifier]


class Maintenance(TypedDict):
    enabled: Boolean


class Task(TypedDict):
    task_id: Identifier


class Extend(Task):
    expires_at: AwareDatetime


class Logs(Task):
    tail: NotRequired[Annotated[int, Field(strict=True, ge=1, le=10000)]]


class Keys(Task):
    keys: list[Annotated[str, Field(pattern=r"^[^\r\n]*$")]]


class PeerKeys(TypedDict):
    task_id: UUID


class PeerLeases(TypedDict):
    leases: list[PeerLease]


class PeerTarget(TypedDict):
    target: UUID
    owner: Identifier


class PeerReject(TypedDict):
    session: UUID


class PrepareVolume(TypedDict):
    owner: Identifier
    request: VolumeRequest


class Volume(TypedDict):
    owner: Identifier
    volume_id: Identifier


class Resize(Volume):
    size_gib: Annotated[Quantity, Field(gt=0)]
    pool: NotRequired[Identifier]
    resize_id: NotRequired[Identifier]


class DiscardVolume(Volume):
    allow_missing: NotRequired[Boolean]


class CopyVolume(Volume):
    destination: VolumeRequest


class Image(TypedDict):
    owner: Identifier
    image_id: Identifier


class SaveImage(Image, Task):
    pass


class ExportImage(Image):
    stream_id: NotRequired[StreamID]
    transfer_id: NotRequired[Identifier]


class ImportImage(Image):
    architecture: Literal["amd64", "arm64"]
    stream_id: StreamID
    transfer_id: NotRequired[Identifier]
    resume_only: NotRequired[Boolean]


class CancelBuild(TypedDict):
    build_id: Identifier


class DatasetList(TypedDict):
    path: NotRequired[RelativePath]


class DatasetManifest(TypedDict):
    paths: NotRequired[list[RelativePath]]


class DatasetPath(TypedDict):
    path: RelativePath


class DatasetExport(DatasetPath):
    offset: NotRequired[Size]
    size_bytes: Size
    modified: Annotated[float, Field(allow_inf_nan=False)]


def validate_export(payload: DatasetExport) -> DatasetExport:
    if payload.get("offset", 0) > payload["size_bytes"]:
        raise ValueError("The offset exceeds the file size.")
    return payload


class DatasetImport(TypedDict):
    session_id: DatasetSessionID
    action: Literal["prepare", "file", "verify", "commit"]


class DatasetPrepare(DatasetImport):
    stream_id: StreamID
    paths: NotRequired[list[RelativePath]]


class DatasetFile(DatasetImport, DatasetPath):
    pass


class CleanupItem(TypedDict):
    id: Identifier
    owner: Identifier


class Cleanup(TypedDict, total=False):
    volumes: list[CleanupItem]
    images: list[CleanupItem]
    streams: list[StreamID]
    dataset_sessions: list[DatasetSessionID]


PAYLOADS: dict[Operation, TypeAdapter[Any]] = {
    Operation.EVENTS_ACK: TypeAdapter(Identifiers),
    Operation.RESOURCE_ASSESS: TypeAdapter(ResourceIntent),
    Operation.MAINTENANCE: TypeAdapter(Maintenance),
    Operation.TASK_START: TypeAdapter(TaskSpec),
    Operation.TASK_STOP: TypeAdapter(Task),
    Operation.TASK_ACK: TypeAdapter(Identifiers),
    Operation.TASK_STATUS: TypeAdapter(Task),
    Operation.TASK_EXTEND: TypeAdapter(Extend),
    Operation.TASK_LOGS: TypeAdapter(Logs),
    Operation.TASK_KEYS: TypeAdapter(Keys),
    Operation.PEER_KEYS: TypeAdapter(PeerKeys),
    Operation.PEER_LEASES: TypeAdapter(PeerLeases),
    Operation.PEER_SOURCE: TypeAdapter(PeerRequest),
    Operation.PEER_TARGET: TypeAdapter(PeerTarget),
    Operation.PEER_REJECT: TypeAdapter(PeerReject),
    Operation.STORAGE_PREPARE: TypeAdapter(PrepareVolume),
    Operation.STORAGE_RESIZE: TypeAdapter(Resize),
    Operation.STORAGE_USAGE: TypeAdapter(Volume),
    Operation.STORAGE_DELETE: TypeAdapter(Volume),
    Operation.STORAGE_DISCARD_UNBOUND: TypeAdapter(DiscardVolume),
    Operation.STORAGE_COPY: TypeAdapter(CopyVolume),
    Operation.IMAGE_SAVE: TypeAdapter(SaveImage),
    Operation.IMAGE_BUILD: TypeAdapter(BuildSpec),
    Operation.BUILD_CANCEL: TypeAdapter(CancelBuild),
    Operation.IMAGE_DELETE: TypeAdapter(Image),
    Operation.IMAGE_EXPORT: TypeAdapter(ExportImage),
    Operation.IMAGE_IMPORT: TypeAdapter(ImportImage),
    Operation.DATASETS_LIST: TypeAdapter(DatasetList),
    Operation.DATASETS_MANIFEST: TypeAdapter(DatasetManifest),
    Operation.DATASETS_DOWNLOAD: TypeAdapter(DatasetPath),
    Operation.DATASETS_EXPORT: TypeAdapter(Annotated[DatasetExport, AfterValidator(validate_export)]),
    Operation.DATASETS_IMPORT: TypeAdapter(DatasetImport),
    Operation.CLEANUP: TypeAdapter(Cleanup),
}
DATASET_IMPORT: dict[str, TypeAdapter[Any]] = {
    "prepare": TypeAdapter(DatasetPrepare),
    "file": TypeAdapter(DatasetFile),
    "verify": TypeAdapter(DatasetFile),
}


def parse_payload(operation, raw):
    adapter = PAYLOADS.get(operation)
    if adapter is None:
        return raw
    payload = adapter.validate_python(raw)
    if operation == Operation.DATASETS_IMPORT and payload["action"] in DATASET_IMPORT:
        return DATASET_IMPORT[payload["action"]].validate_python(raw)
    return payload
