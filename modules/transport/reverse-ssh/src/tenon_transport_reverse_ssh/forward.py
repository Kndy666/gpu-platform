"""Supervise one dedicated SSH forwarding connection."""

import logging
import socket
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Condition, Event, Thread
from time import monotonic


logger = logging.getLogger(__name__)


class SSHForward:
    direct_address = None

    def __init__(self, node_id, port, launch, register):
        self.node_id, self.port = node_id, port
        self.launch, self.register = launch, register
        self.changed = Condition()
        self.stopped = Event()
        self.path: Path | None = None
        self.worker = Thread(target=self.supervise, name="ssh-forward", daemon=True)
        self.worker.start()

    @property
    def ready(self) -> bool:
        with self.changed:
            return self.path is not None and not self.stopped.is_set()

    def connect(self, timeout: float, *, wait: bool = False) -> socket.socket:
        deadline = monotonic() + timeout
        with self.changed:
            if wait:
                self.changed.wait_for(lambda: self.path is not None or self.stopped.is_set(), timeout)
            path = self.path
            if path is None or self.stopped.is_set():
                raise ConnectionError("transport.forward_unavailable")
        channel = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            channel.settimeout(max(0, deadline - monotonic()))
            channel.connect(str(path))
        except BaseException:
            channel.close()
            raise
        return channel

    def supervise(self):
        delay = 1
        failed = False
        while not self.stopped.is_set():
            try:
                with TemporaryDirectory(prefix="tenon-ssh-") as directory:
                    root = Path(directory)
                    control, path = root / "control", root / "forward"
                    process = self.launch(control)
                    try:
                        deadline = monotonic() + 10
                        while not control.exists():
                            if process.poll() is not None or monotonic() >= deadline:
                                raise ConnectionError("transport.forward_start_failed")
                            if self.stopped.wait(0.05):
                                return
                        if self.stopped.is_set():
                            return
                        self.register(control, path)
                        if not path.is_socket() or process.poll() is not None:
                            raise ConnectionError("transport.forward_start_failed")
                        with self.changed:
                            self.path = path
                            self.changed.notify_all()
                        delay, failed = 1, False
                        while process.poll() is None:
                            if self.stopped.wait(0.5):
                                return
                        raise ConnectionError("transport.forward_disconnected")
                    finally:
                        with self.changed:
                            self.path = None
                        if process.poll() is None:
                            process.terminate()
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
            except (OSError, subprocess.SubprocessError) as exc:
                if not failed and not self.stopped.is_set():
                    logger.warning("SSH forward unavailable for node %s port %s (%s)",
                                   self.node_id, self.port, type(exc).__name__)
                failed = True
            if self.stopped.wait(delay):
                return
            delay = min(delay * 2, 30)

    def close(self):
        with self.changed:
            self.stopped.set()
            self.changed.notify_all()
        self.worker.join(timeout=5)
