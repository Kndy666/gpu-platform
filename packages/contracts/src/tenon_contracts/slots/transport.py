from abc import ABC, abstractmethod
from contextlib import AbstractContextManager
from socket import socket
from typing import Iterable, Protocol

from ..handoffs import PortConnection
from ..messages import Command, Reply
from ..module import Module


class PortForward(Protocol):
    """A process-local forwarding lifetime, independent of the service behind it."""

    @property
    def direct_address(self) -> PortConnection | None:
        """An address entry can publish directly, when the transport provides one."""
        ...

    @property
    def ready(self) -> bool:
        """Whether the transport is ready to accept a dial, without probing the target."""
        ...

    def connect(self, timeout: float, *, wait: bool = False) -> socket:
        """Open one client connection. Optionally wait for the transport within the same deadline."""
        ...


class Transport(Module, ABC):
    @abstractmethod
    def request(self, endpoint: str, command: Command) -> Reply: ...

    @abstractmethod
    def online(self, endpoint: str) -> bool: ...

    @abstractmethod
    def send_stream(self, endpoint: str, stream_id: str, chunks: Iterable[bytes]) -> int: ...

    @abstractmethod
    def receive_stream(self, endpoint: str, stream_id: str) -> Iterable[bytes]: ...

    @abstractmethod
    def open_port(self, endpoint: str, port: int) -> AbstractContextManager[PortForward]: ...
