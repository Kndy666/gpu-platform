"""Isolated protocol peers for transport implementations and their adapters."""

import shlex
import socket
import socketserver
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..handoffs import PortConnection
from ..messages import Reply, encode_message, read_message


@contextmanager
def running(server):
    with server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join(timeout=2)


@contextmanager
def protocol_peer(path):
    data = {}

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            request = read_message(self.rfile)
            if request.get("channel") == "stream":
                identity = request["stream_id"]
                if request["direction"] == "upload":
                    data[identity] = self.rfile.read()
                    self.wfile.write(
                        encode_message(Reply(id=identity, ok=True, data={"size_bytes": len(data[identity])}))
                    )
                else:
                    self.wfile.write(
                        encode_message(Reply(id=identity, ok=True, data={"size_bytes": len(data[identity])}))
                    )
                    self.wfile.write(data[identity])
            else:
                self.wfile.write(encode_message(Reply(id=request["id"], ok=True)))

    with running(socketserver.ThreadingUnixStreamServer(str(path), Handler)):
        yield str(path)


@contextmanager
def echo_peer():
    class Echo(socketserver.BaseRequestHandler):
        def handle(self):
            while data := self.request.recv(65536):
                self.request.sendall(data)

    with running(socketserver.ThreadingTCPServer(("127.0.0.1", 0), Echo)) as server:
        yield server.server_address[1]


@dataclass
class DirectForward:
    direct_address: PortConnection
    ready: bool = True

    def connect(self, timeout, *, wait=False):
        return socket.create_connection((self.direct_address.host, self.direct_address.port), timeout=timeout)


class ForwardProcess:
    """Emulate SSH's private control socket and local forward using isolated sockets."""

    def __init__(self, control):
        self.control = control
        self.control.touch()
        self.server = None
        self.ended = False

    def register(self, specification):
        path, target, remote = specification.rsplit(":", 2)

        class Forward(socketserver.BaseRequestHandler):
            def handle(self):
                with socket.create_connection((target, int(remote)), timeout=2) as upstream:
                    while data := self.request.recv(65536):
                        upstream.sendall(data)
                        remaining = len(data)
                        while remaining:
                            received = upstream.recv(remaining)
                            if not received:
                                return
                            self.request.sendall(received)
                            remaining -= len(received)

        class Listener(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

        self.server = Listener(path, Forward)
        self.worker = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.worker.start()

    def poll(self):
        return 0 if self.ended else None

    def terminate(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.worker.join(timeout=2)
        self.control.unlink(missing_ok=True)
        self.ended = True

    def wait(self, timeout=None):
        return 0


class LocalSSH:
    def __init__(self):
        self.forwards = {}

    def popen(self, arguments, **options):
        if "-N" in arguments:
            control = Path(arguments[arguments.index("-S") + 1])
            process = ForwardProcess(control)
            self.forwards[control] = process
            return process
        return subprocess.Popen(shlex.split(arguments[-1]), **options)

    def run(self, arguments, **options):
        control = Path(arguments[arguments.index("-S") + 1])
        self.forwards[control].register(arguments[arguments.index("-L") + 1])
