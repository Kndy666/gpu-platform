import pytest

from tenon_contracts.handoffs import PortConnection
from tenon_contracts.module import ModuleContext
from tenon_contracts.testing import EntryContract
from tenon_contracts.testing.channels import DirectForward
from tenon_entry_local.module import Module

pytest_plugins = ["tenon_contracts.testing.fixtures"]


@pytest.fixture
def entry(tmp_path):
    return Module(ModuleContext(state_directory=tmp_path))


@pytest.fixture
def connection():
    return DirectForward(PortConnection(host="127.0.0.1", port=2222))


@pytest.fixture
def public_port(connection):
    return connection.direct_address.port


class TestLocalEntryContract(EntryContract):
    pass
