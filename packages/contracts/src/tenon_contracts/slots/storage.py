from abc import ABC, abstractmethod

from ..handoffs import Volume, VolumeRequest, VolumeUsage
from ..assessment import ResourceAssessment, ResourceIntent
from ..module import Module
from ..resources import Quantity, ResourceUsage


class Storage(Module, ABC):
    @abstractmethod
    def assess(self, intent: ResourceIntent) -> ResourceAssessment: ...

    @abstractmethod
    def create(self, owner: str, request: VolumeRequest) -> Volume: ...

    @abstractmethod
    def get(self, volume_id: str, owner: str) -> Volume: ...

    @abstractmethod
    def resize(
        self, volume_id: str, owner: str, size_gib: Quantity, *, pool: str | None = None, resize_id: str | None = None,
    ) -> Volume:
        """Resize a volume, honoring the destination pool name and keeping retries scoped to resize_id."""
        ...

    @abstractmethod
    def delete(self, volume_id: str, owner: str) -> None: ...

    def discard_unbound(self, volume_id: str, owner: str, *, allow_missing: bool = False) -> bool:
        """Release never-provisioned storage or return false to preserve it."""
        return False

    @abstractmethod
    def copy(self, volume_id: str, owner: str, destination: VolumeRequest) -> Volume: ...

    def usage(self, volume_id: str, owner: str) -> VolumeUsage:
        """Inspect current filesystem usage for an allocated volume when supported."""
        return VolumeUsage()

    @abstractmethod
    def resources(self) -> ResourceUsage: ...
