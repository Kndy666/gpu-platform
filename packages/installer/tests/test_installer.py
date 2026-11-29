from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest
import yaml
from typer.testing import CliRunner

from tenon_contracts.config import TenonConfig
from tenon_contracts.module import Module, ModuleDescriptor
from tenon_installer.checks import CompatibilityError, validate
from tenon_installer.compose import merge_fragment
from tenon_installer.compose import render_compose
from tenon_installer.config import load_config, resolve_host
from tenon_installer.lifecycle import Installer
from tenon_installer.order import installation_order


def implementation(slot, *, provides=None, accepts=None, requires=None, dependencies=None):
    return type(f"Example{slot.title()}", (Module,), {"descriptor": ModuleDescriptor(
        name="example", slot=slot, version="1.0", side="both",
        provides=provides or {}, accepts=accepts or {}, requires=requires or {}, dependencies=dependencies or [],
    )})


@pytest.fixture
def implementations():
    return {
        "auth": implementation("auth"),
        "runtime": implementation("runtime", provides={"snapshot": {"layer"}},
                                   accepts={"volume": {"directory"}, "image": {"archive"}, "readonly_directory": {"local"}}),
        "storage": implementation("storage", provides={"volume": {"directory"}}),
        "registry": implementation("registry", provides={"image": {"archive"}}, accepts={"snapshot": {"layer"}}),
        "transport": implementation("transport", provides={"port": {"tcp"}, "stream": {"bytes"}}),
        "entry": implementation("entry", accepts={"port": {"tcp"}}),
    }


@pytest.fixture
def config(tmp_path):
    return TenonConfig.model_validate({
        "cluster": {"state_directory": str(tmp_path / "state")},
        "control": {"auth": {"module": "example"}},
        "defaults": {"slots": {slot: {"module": "example"} for slot in ("runtime", "storage", "registry")}},
        "hosts": {"primary": {"roles": ["control", "node"]}},
    })


@pytest.fixture
def loader(implementations):
    def load(slot, name):
        cls = implementations[slot]
        # Local transport and entry are selected automatically for a colocated node.
        if name == "local":
            return type(f"Local{slot}", (cls,), {"descriptor": cls.descriptor.model_copy(update={"name": "local"})})
        return cls
    return load


def test_overrides_merge_parameters_and_explicitly_disable_modules(tmp_path):
    base = tmp_path / "base.yaml"
    base.write_text(yaml.safe_dump({
        "defaults": {"slots": {"gpu": {"module": "example", "options": {"limit": 8}}},
                     "parameters": {"cache": {"limit": 8, "mode": "disk"}}},
        "hosts": {"unused": {"roles": ["control", "node"]}},
    }))
    path = tmp_path / "cluster.yaml"
    path.write_text(yaml.safe_dump({
        "defaults": {"parameters": {"cache": {"limit": 16}}},
        "hosts": {"primary": {"roles": ["control", "node"], "slots": {"gpu": None},
                              "parameters": {"cache": {"limit": 32}}}},
    }))
    parsed = load_config(path, base)
    resolved = resolve_host(parsed, "primary")
    assert set(parsed.hosts) == {"primary"}
    assert resolved.slots["gpu"] is None
    assert resolved.parameters["cache"] == {"limit": 32, "mode": "disk"}
    assert resolved.features.image_sync is False
    assert resolved.features.dataset_sync is False


def test_providers_install_before_consumers_with_snapshot_feedback(implementations):
    order = installation_order({slot: cls.descriptor for slot, cls in implementations.items()})
    assert order.index("storage") < order.index("runtime")
    assert order.index("registry") < order.index("runtime")
    assert order.index("transport") < order.index("entry")


def test_cycles_are_rejected():
    descriptors = {
        "runtime": implementation("runtime", dependencies=["storage"]).descriptor,
        "storage": implementation("storage", dependencies=["runtime"]).descriptor,
    }
    with pytest.raises(ValueError):
        installation_order(descriptors)


@pytest.mark.parametrize("forms", [set(), {"block"}])
def test_storage_requires_a_compatible_volume_handoff(config, loader, implementations, forms):
    implementations["storage"] = implementation("storage", provides={"volume": forms})
    with pytest.raises(CompatibilityError) as result:
        validate(config, "primary", loader=loader)
    assert any(issue.code == "handoff.required_volume_unavailable" for issue in result.value.issues)


def test_optional_provider_is_checked_when_present(config, loader, implementations):
    implementations["registry"] = implementation("registry", provides={"image": {"other"}}, accepts={"snapshot": {"layer"}})
    with pytest.raises(CompatibilityError) as result:
        validate(config, "primary", loader=loader)
    assert any(issue.code == "handoff.incompatible" for issue in result.value.issues)


def test_feature_prerequisites_and_runtime_requirements(config, loader, implementations):
    config.defaults.slots["registry"] = None
    implementations["storage"] = implementation("storage", provides={"volume": {"directory"}}, requires={"runtime": {"different"}})
    with pytest.raises(CompatibilityError) as result:
        validate(config, "primary", loader=loader)
    assert {issue.code for issue in result.value.issues} >= {
        "feature.save_environment_unavailable", "module.requirement_unavailable",
    }


def test_command_lists_replace_and_mount_lists_extend():
    result = merge_fragment({"command": ["a"], "volumes": ["a:/a"]}, {"command": ["b"], "volumes": ["b:/b", "a:/a"]})
    assert result == {"command": ["b"], "volumes": ["a:/a", "b:/b"]}


def test_single_host_always_runs_login_service_with_host_network(config, loader, tmp_path):
    modules = validate(config, "primary", loader=loader)
    services = render_compose(config, "primary", modules, tmp_path / "cluster.yaml")["services"]
    links = services["links"]
    assert links["network_mode"] == "host"
    assert links["command"][-1] == "links"
    assert links["image"] == services["web"]["image"]
    assert links["volumes"] == services["loop"]["volumes"]
    assert links["environment"]["TENON_CONFIG"] == services["loop"]["environment"]["TENON_CONFIG"]


@pytest.mark.parametrize("roles", [["control"], ["control", "node"], ["node"]])
def test_control_hosts_publish_the_panel_on_the_configured_port(config, tmp_path, roles):
    config.cluster.panel_image = "registry.example/panel:custom"
    config.hosts["primary"].roles = roles
    config.hosts["primary"].parameters = {"web_port": 9012}
    services = render_compose(config, "primary", {}, tmp_path / "cluster.yaml")["services"]
    if "control" not in roles:
        assert "panel" not in services and "web" not in services
        return
    panel = services["panel"]
    assert panel["image"] == config.cluster.panel_image
    assert panel["ports"] == ["9012:80"] and "ports" not in services["web"]
    assert panel["depends_on"] == ["web"] and panel["init"] and panel["restart"] == "unless-stopped"
    assert panel["healthcheck"]["test"][-1] == "http://127.0.0.1/"
    allowed_hosts = services["web"]["environment"]["TENON_ALLOWED_HOSTS"].split(",")
    assert {config.cluster.public_host, "localhost", "127.0.0.1", "web"} <= set(allowed_hosts)


def node_report(node_id="primary", maintenance=True, tasks=None, age=0):
    return {"node_id": node_id, "observed_at": datetime.now(timezone.utc) - timedelta(seconds=age),
            "maintenance": maintenance, "tasks": tasks or []}


@pytest.mark.parametrize("report", [
    node_report(maintenance=False), node_report(tasks=[{"id": "work", "state": "running"}]),
    node_report(tasks=[{"id": "work", "state": "queued"}]),
    node_report(tasks=[{"id": "work", "state": "starting"}]), node_report(age=120), node_report(node_id="other"),
])
def test_upgrade_rejects_busy_unmaintained_or_stale_nodes_before_side_effects(config, loader, tmp_path, report):
    calls = []
    instance = Installer(config, "primary", tmp_path / "deploy", loader=loader,
                         runner=lambda *args, **kwargs: calls.append(args), state_probe=lambda name: report)
    with pytest.raises(RuntimeError):
        instance.upgrade()
    assert not calls
    assert not instance.directory.exists()


@pytest.mark.parametrize("roles, expected", [(["control", "node"], ["primary"]), (["control"], [])])
def test_upgrade_checks_only_the_targets_execution_role(config, loader, tmp_path, roles, expected):
    config = worker_configuration(config)
    config.hosts["primary"].roles = roles
    queried = []

    def probe(name):
        queried.append(name)
        return node_report(name, maintenance=name == "primary",
                           tasks=[] if name == "primary" else [{"id": "work", "state": "running"}])

    instance = Installer(config, "primary", tmp_path, loader=loader, state_probe=probe)
    assert list(instance.check_maintenance()) == expected
    assert queried == expected


def test_installed_setup_fingerprint_survives_interpreter_restart(config, tmp_path):
    import os
    import subprocess
    import sys

    path = tmp_path / "config.json"
    path.write_text(config.model_dump_json())
    script = """
import sys
from pathlib import Path
from types import SimpleNamespace
from tenon_contracts.config import TenonConfig, ModuleSelection
from tenon_contracts.module import ModuleDescriptor
from tenon_installer.lifecycle import Installer

config = TenonConfig.model_validate_json(Path(sys.argv[1]).read_text())
forms = {"image": {"archive", "directory", "reference", "layer"}}
descriptor = ModuleDescriptor(name="example", slot="runtime", version="1.0", side="both",
                              provides=forms, accepts=forms, requires=forms)
module = SimpleNamespace(descriptor=descriptor, selection=ModuleSelection(module="example"))
print(Installer(config, "primary", Path.cwd()).setup_fingerprint({"runtime": module}))
"""
    values = [subprocess.check_output([sys.executable, "-c", script, str(path)], text=True,
                                      env={**os.environ, "PYTHONHASHSEED": seed}) for seed in ("1", "2")]
    assert values[0] == values[1]


def test_upgrade_stops_services_before_schema_validation(config, loader, tmp_path):
    calls = []
    instance = Installer(config, "primary", tmp_path / "deploy", loader=loader,
                         runner=lambda args, **kwargs: calls.append(args) or SimpleNamespace(returncode=0),
                         facts={"os": "ubuntu", "version": "24.04", "architecture": "amd64"},
                         state_probe=lambda name: node_report(name))
    instance.directory.mkdir()
    instance.record_setup(validate(config, "primary", loader=loader))
    instance.upgrade()
    stop = next(index for index, call in enumerate(calls) if call[-1] == "stop")
    initialize = next(index for index, call in enumerate(calls) if "initdb" in call)
    up = next(index for index, call in enumerate(calls) if "up" in call)
    assert stop < initialize < up
    assert (instance.directory / ".env").stat().st_mode & 0o777 == 0o600


def test_offline_image_preparation_requires_every_image(config, loader, tmp_path):
    config.hosts["primary"].parameters = {"offline": True}
    calls = []
    instance = Installer(config, "primary", tmp_path, loader=loader,
                         runner=lambda args, **kwargs: calls.append(args) or SimpleNamespace(returncode=1))
    with pytest.raises(RuntimeError):
        instance.prepare_images({"compose": {"services": {"job": {"image": "example:1"}}}})
    assert all("pull" not in call for call in calls)


def test_image_archives_are_loaded_before_presence_checks(config, loader, tmp_path):
    archive = tmp_path / "images.tar"
    archive.write_bytes(b"archive-fixture")
    config.hosts["primary"].parameters = {"offline": True, "image_archives": [str(archive)]}
    calls = []
    instance = Installer(config, "primary", tmp_path, loader=loader,
                         runner=lambda args, **kwargs: calls.append(args) or SimpleNamespace(returncode=0))
    instance.prepare_images({"compose": {"services": {"job": {"image": "example:1"}}}})
    assert calls[0][:2] == ["docker", "load"]
    assert calls[1][:3] == ["docker", "image", "inspect"]


@pytest.mark.parametrize("handoff", ["port", "stream"])
def test_transport_requires_complete_handoffs_even_without_sync(config, loader, implementations, handoff):
    provides = {"port": {"tcp"}, "stream": {"bytes"}}
    provides.pop(handoff)
    implementations["transport"] = implementation("transport", provides=provides)
    with pytest.raises(CompatibilityError) as result:
        validate(config, "primary", loader=loader)
    assert any(issue.code == "handoff.transport_required" and issue.parameters["handoff"] == handoff
               for issue in result.value.issues)


def test_remote_entry_cannot_use_another_hosts_transport(config, loader, implementations):
    from tenon_contracts.config import HostConfig
    config.hosts["remote"] = HostConfig.model_validate({"roles": ["node"], "slots": {
        "transport": {"module": "example"}, "entry": {"module": "example"}}})
    def scoped_loader(slot, name):
        if slot == "transport" and name == "example":
            return implementation("transport", provides={"port": {"incompatible"}, "stream": {"bytes"}})
        return loader(slot, name)
    with pytest.raises(CompatibilityError) as result:
        validate(config, "primary", loader=scoped_loader)
    assert any(issue.code == "handoff.entry_port_unavailable" and issue.parameters["module"] == "entry:remote"
               for issue in result.value.issues)


def worker_configuration(config):
    from tenon_contracts.config import HostConfig
    config.hosts["worker"] = HostConfig.model_validate({"roles": ["node"], "slots": {
        "transport": {"module": "example"}, "entry": {"module": "example"}}})
    return config


def test_worker_bundle_requires_target_and_live_local_safety(config, loader, tmp_path):
    config = worker_configuration(config)
    queried = []

    def probe(name):
        queried.append(name)
        return node_report(name, maintenance=name == "worker",
                           tasks=[] if name == "worker" else [{"id": "work", "state": "running"}])

    control = Installer(config, "primary", tmp_path / "control", loader=loader,
                        state_probe=probe)
    report = tmp_path / "maintenance.json"
    assert control.export_maintenance_reports(report, target="worker")["nodes"] == ["worker"]
    assert queried == ["worker"]
    worker = Installer(config, "worker", tmp_path / "worker", loader=loader,
                       state_probe=lambda _: pytest.fail("Workers must not probe controller-local endpoints"))
    with pytest.raises(RuntimeError):
        worker.check_maintenance()
    worker.maintenance_reports = report
    worker.local_state_probe = lambda: node_report("worker")
    assert set(worker.check_maintenance()) == {"worker"}
    worker.local_state_probe = lambda: node_report("worker", tasks=[{"id": "new", "state": "running"}])
    with pytest.raises(RuntimeError):
        worker.check_maintenance()
    assert set(worker.check_maintenance(allow_active_tasks=True)) == {"worker"}
    worker.local_state_probe = lambda: node_report("worker", maintenance=False)
    with pytest.raises(RuntimeError):
        worker.check_maintenance(allow_active_tasks=True)


@pytest.mark.parametrize("mismatch", ["age", "configuration", "target", "node_id"])
def test_active_task_override_preserves_worker_report_checks(config, loader, tmp_path, mismatch):
    config = worker_configuration(config)
    control = Installer(config, "primary", tmp_path / "control", loader=loader,
                        state_probe=lambda name: node_report(name))
    report = tmp_path / "maintenance.json"
    control.export_maintenance_reports(report, target="primary" if mismatch == "target" else "worker")
    bundle = json.loads(report.read_text())
    if mismatch == "age":
        bundle["reports"]["worker"]["observed_at"] = node_report(age=61)["observed_at"].isoformat()
    if mismatch == "configuration":
        bundle["configuration"] = "another-cluster"
    if mismatch == "node_id":
        bundle["reports"]["worker"]["node_id"] = "primary"
    report.write_text(json.dumps(bundle))
    worker = Installer(config, "worker", tmp_path / "worker", loader=loader)
    worker.maintenance_reports = report
    worker.local_state_probe = lambda: node_report("worker", tasks=[{"id": "work", "state": "running"}])
    with pytest.raises(RuntimeError):
        worker.check_maintenance(allow_active_tasks=True)


def test_cli_uses_explicit_active_task_override_for_report_and_upgrade(config, loader, tmp_path, monkeypatch):
    from tenon_installer import cli

    config = worker_configuration(config)
    calls = []

    def active(name):
        return node_report(name, tasks=[{"id": "work", "state": "running"}])

    control = Installer(config, "primary", tmp_path / "control", loader=loader, state_probe=active)
    worker = Installer(config, "worker", tmp_path / "worker", loader=loader,
                       facts={"os": "ubuntu", "version": "24.04", "architecture": "amd64"},
                       runner=lambda argv, **kwargs: calls.append(argv) or SimpleNamespace(returncode=0))
    worker.local_state_probe = lambda: active("worker")
    worker.directory.mkdir()
    worker.record_setup(validate(config, "worker", loader=loader))
    instances = {"primary": control, "worker": worker}
    monkeypatch.setattr(cli, "installer", lambda config, host, output: instances[host])
    cli_runner = CliRunner()
    path = str(tmp_path / "maintenance.json")
    report_args = ["maintenance-report", "--host", "primary", "--target", "worker", "--output", path]
    upgrade_args = ["upgrade", "--host", "worker", "--maintenance-reports", path]
    assert cli_runner.invoke(cli.app, report_args).exit_code == 1
    result = cli_runner.invoke(cli.app, [*report_args, "--allow-active-tasks"])
    assert result.exit_code == 0, result.output
    assert cli_runner.invoke(cli.app, upgrade_args).exit_code == 1
    assert not calls
    result = cli_runner.invoke(cli.app, [*upgrade_args, "--allow-active-tasks"])
    assert result.exit_code == 0, result.output
    assert any(argv[-1] == "stop" for argv in calls)


@pytest.mark.parametrize("busy_node", ["primary", "worker"])
def test_uninstall_requires_cluster_wide_maintenance_without_active_tasks(config, loader, tmp_path, busy_node):
    config = worker_configuration(config)
    calls = []
    control = Installer(config, "primary", tmp_path / "control", loader=loader,
                        state_probe=lambda name: node_report(
                            name, tasks=[{"id": "work", "state": "running"}] if name == busy_node else []
                        ))
    report = tmp_path / "maintenance.json"
    control.export_maintenance_reports(report, allow_active_tasks=True)
    worker = Installer(config, "worker", tmp_path / "worker", loader=loader,
                       runner=lambda argv, **kwargs: calls.append(argv))
    worker.maintenance_reports = report
    worker.local_state_probe = lambda: node_report("worker")
    with pytest.raises(RuntimeError):
        worker.uninstall()
    assert not calls


def test_upgrade_rechecks_maintenance_after_image_preparation(config, loader, tmp_path):
    calls = []
    probes = 0
    def probe(name):
        nonlocal probes
        probes += 1
        return node_report(name, maintenance=probes == 1)
    instance = Installer(config, "primary", tmp_path / "deploy", loader=loader,
                         runner=lambda argv, **kwargs: calls.append(argv) or SimpleNamespace(returncode=0),
                         facts={"os": "ubuntu", "version": "24.04", "architecture": "amd64"}, state_probe=probe)
    with pytest.raises(RuntimeError):
        instance.upgrade()
    assert not any(call[-1] == "stop" for call in calls)


def test_upgrade_reapplies_changed_host_configuration_only_after_stop(config, loader, tmp_path):
    calls = []
    instance = Installer(config, "primary", tmp_path / "deploy", loader=loader,
                         runner=lambda argv, **kwargs: calls.append(argv) or SimpleNamespace(returncode=0),
                         facts={"os": "ubuntu", "version": "24.04", "architecture": "amd64"},
                         state_probe=lambda name: node_report(name))
    instance.prepare_host = lambda modules, order, facts: calls.append(["host-setup"])
    instance.upgrade()
    assert next(index for index, call in enumerate(calls) if call[-1] == "stop") < calls.index(["host-setup"])
    calls.clear()
    instance.upgrade()
    assert ["host-setup"] not in calls
    config.defaults.parameters["changed"] = True
    instance.upgrade()
    assert calls.count(["host-setup"]) == 1


def test_duplicate_configuration_values_are_rejected(tmp_path):
    from tenon_installer.config import load_config

    config = tmp_path / "cluster.yaml"
    config.write_text("hosts:\n  main:\n    roles: [control, node]\ncluster:\n  public_host: first.test\n  public_host: second.test\n")
    with pytest.raises(ValueError, match="Duplicate configuration key"):
        load_config(config)


def test_bundled_defaults_keep_sqlite_with_custom_state_directory(tmp_path):
    from tenon_installer.config import load_config

    config = tmp_path / "cluster.yaml"
    config.write_text("cluster:\n  state_directory: /srv/cluster\n")
    resolved = load_config(config)
    assert resolved.control.database["name"] == "tenon.sqlite3"
    assert resolved.defaults.parameters["network"]["private_ports"] == [6443, 10250]


def test_installation_handoffs_reach_consumers_after_providers(config, loader, implementations, tmp_path, monkeypatch):
    import tenon_installer.lifecycle as lifecycle

    monkeypatch.setattr(lifecycle, "prepare_docker", lambda _: None)
    monkeypatch.setattr(lifecycle, "configure_firewall", lambda _: None)
    handoff = {"form": "custom-image", "endpoint": "registry.test", "ca_file": str(tmp_path / "ca.crt")}
    seen = []
    implementations["registry"].install = classmethod(lambda cls, context: context.installation_handoffs.setdefault("image", []).append(handoff))
    implementations["runtime"].install = classmethod(lambda cls, context: seen.extend(context.installation_handoffs["image"]))
    instance = Installer(config, "primary", tmp_path, loader=loader, runner=lambda *args, **kwargs: None)
    modules = validate(config, "primary", loader=loader)
    order = installation_order({key: module.descriptor for key, module in modules.items()})
    instance.prepare_host(modules, order, {})
    assert seen == [handoff]


def test_yaml_anchor_overrides_remain_supported():
    from tenon_installer.config import parse_yaml

    value = parse_yaml("base: &base\n  enabled: true\ncopy:\n  <<: *base\n  enabled: false\n")
    assert value['base']['enabled'] is True
    assert value['copy']['enabled'] is False


def test_module_option_model_rejects_unknown_values_before_install(config, loader, implementations):
    from tenon_contracts.base import Contract
    from pydantic import ValidationError

    class Options(Contract):
        count: int = 1
        endpoint: str | None = None

    implementations['storage'].options_model = Options
    config.defaults.slots['storage'].options = {'count': '3', 'endpoint': None}
    selected = validate(config, 'primary', loader=loader)
    assert selected['storage'].selection.options == {'count': 3}
    config.defaults.slots['storage'].options = {'misspelled': True}
    with pytest.raises(ValidationError):
        validate(config, 'primary', loader=loader)


def test_public_dataset_mount_is_persistent_and_feature_scoped(config, loader, tmp_path):
    path = str(tmp_path / "public")
    config.defaults.parameters["datasets"] = path
    document = Installer(config, "primary", tmp_path, loader=loader).plan()["compose"]
    assert f"{path}:{path}" in document["services"]["node"]["volumes"]
    config.defaults.features.public_datasets = False
    document = Installer(config, "primary", tmp_path, loader=loader).plan()["compose"]
    assert f"{path}:{path}" not in document["services"]["node"]["volumes"]
    config.defaults.features.public_datasets = True
    config.defaults.parameters["datasets"] = "relative/path"
    with pytest.raises(CompatibilityError) as result:
        validate(config, "primary", loader=loader)
    assert any(issue.code == 'feature.datasets_path_invalid' for issue in result.value.issues)
