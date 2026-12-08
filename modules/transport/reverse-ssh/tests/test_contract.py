import shutil
import subprocess

import pytest

from tenon_contracts.module import ModuleContext
from tenon_contracts.testing import TransportContract
from tenon_contracts.testing.channels import LocalSSH, echo_peer, protocol_peer
from tenon_transport_reverse_ssh.module import Module

pytest_plugins = ["tenon_contracts.testing.fixtures"]


@pytest.fixture
def endpoint(tmp_path):
    with protocol_peer(tmp_path / "node.sock") as path:
        yield path


@pytest.fixture
def transport(tmp_path, endpoint):
    ssh = LocalSSH()
    return Module(
        ModuleContext(state_directory=tmp_path, options={"socket_path": endpoint, "identity": "fixture-key"}),
        popen=ssh.popen, run=ssh.run,
    )


@pytest.fixture
def echo_port():
    with echo_peer() as port:
        yield port


class TestSSHTransportContract(TransportContract):
    pass


@pytest.mark.skipif(shutil.which("ssh") is None, reason="requires the OpenSSH client")
def test_login_listener_does_not_join_the_persistent_ssh_master(transport, endpoint, echo_port, tmp_path):
    config = tmp_path / "ssh_config"
    config.write_text(f"Host *\n  ControlMaster auto\n  ControlPath {tmp_path}/master\n  ControlPersist 60\n")
    popen = transport.popen
    settings_seen = []

    def launch(arguments, **options):
        settings = subprocess.check_output(
            ["ssh", "-G", "-F", str(config), *arguments[1:]], text=True
        )
        effective = dict(line.split(" ", 1) for line in settings.splitlines() if " " in line)
        settings_seen.append(effective)
        return popen(arguments, **options)

    transport.popen = launch
    with transport.open_port(endpoint, echo_port) as forward:
        with forward.connect(timeout=2, wait=True):
            pass
        assert settings_seen[0]["controlmaster"] in {"yes", "true"}
        assert settings_seen[0]["controlpath"] != str(tmp_path / "master")
        assert settings_seen[0]["controlpersist"] in {"no", "0"}
    with pytest.raises(ConnectionError):
        forward.connect(timeout=2)
