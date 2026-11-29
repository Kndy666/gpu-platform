# Deployment and operations

[Home](../../README.md) · [简体中文](../zh/operations.md) · [Configuration](configuration.md)

Start with one server and add execution servers later using the same cluster file. Tenon services run through Docker Compose, while the installer prepares host dependencies required by your selected modules.

## Install

Use Ubuntu 22.04 or 24.04 on AMD64 or ARM64. Mount your data disks and install the driver for your accelerator before setup.

From the repository root, copy the default configuration and install `tenonctl`:

```bash
cp config/tenon.default.yaml cluster.yaml
sudo ./packages/installer/bootstrap.sh
```

Edit these settings in `cluster.yaml` before continuing:

| Setting | What to choose |
| --- | --- |
| `cluster.public_host` | Hostname or IP users open in the browser and use for SSH |
| `cluster.control_image`, `cluster.panel_image`, `cluster.node_image` | Image tags built locally or published to your registry |
| `hosts.main.architecture` | `amd64` or `arm64` |
| `defaults.slots.storage.options.pools` | Mounted data disk paths |
| `defaults.slots.metrics.options.pools` | Matching paths when disk monitoring is enabled |
| `defaults.parameters.datasets` | Shared datasets directory |
| `hosts.<name>.slots` | Per-host module choices; set `gpu: null` for CPU-only servers |

To build images locally on each target architecture and match the tags in `cluster.yaml`:

```bash
docker build -f docker/control/Dockerfile -t tenon-control:0.4.0 .
docker build -f docker/panel/Dockerfile -t tenon-panel:0.4.0 .
docker build -f docker/node/Dockerfile -t tenon-node:0.4.0 .
```

Validate, review the plan, and install:

```bash
sudo tenonctl validate --config cluster.yaml --host main
sudo tenonctl plan --config cluster.yaml --host main
sudo tenonctl install --config cluster.yaml --host main
```

The installer verifies module compatibility, prepares host infrastructure, initializes the database, and starts Docker Compose services. The default deployment directory is `/var/lib/tenon/deploy/main` (override with `--output PATH`).

Open `http://YOUR_HOST:8000`, read `TENON_INITIAL_ADMIN_PASSWORD` from the generated root-only `.env`, sign in as `admin`, and change the password. The standard environment image builds automatically once the node's build and registry services are ready.

For HTTPS, place a TLS reverse proxy in front of `panel` and set `parameters.https: true` and `parameters.public_origin` on the control host. See the [configuration reference](configuration.md) for reverse proxy, storage pool, cache, and sync tuning.

## Manage with Compose

```bash
sudo docker compose -f /var/lib/tenon/deploy/main/compose.yaml ps
sudo docker compose -f /var/lib/tenon/deploy/main/compose.yaml logs --tail 100
sudo docker compose -f /var/lib/tenon/deploy/main/compose.yaml up -d
```

Control hosts run `panel` (Nginx serving the Vue SPA and proxying `/api/` and `/healthz` to `web`), `web` (internal API service), `loop`, `links`, and `notifier` when notifications are configured. Execution hosts run `node` and selected module services such as `registry` and `builder`. Host-mounted state and data disks persist across container rebuilds.

## Add a server

Add the remote server to `cluster.yaml`:

```yaml
hosts:
  compute-a:
    roles: [node]
    architecture: arm64
    address: 127.0.0.1
    slots:
      gpu: null
      transport:
        module: reverse-ssh
        options:
          host: 127.0.0.1
          ssh_port: 2201
          ssh_user: tenon
          identity: compute-a
          key_directory: /var/lib/tenon/ssh-keys
      entry:
        module: controller-forward
        options:
          public_host: compute.example.edu
```

Prepare a dedicated node SSH key and verified `known_hosts` in `key_directory`, and grant the remote SSH account access to the node socket group (default GID `10001`). Install `compute-a` with the same `cluster.yaml`, then apply the updated file on the control host using the upgrade procedure below.

On an ARM64 Ascend 310P server, set `slots.gpu.module: ascend` and provide images with a matching CANN stack. See the [module guide](modules.md) for all slot options.

## Monitoring and usage reports

- **Administration → Live load**: real-time CPU, memory, GPU/NPU, disk, and network readings plus compressed metrics history (1-minute samples for 7 days, 15-minute aggregates for 90 days, hourly aggregates for 365 days).
- **Administration → Usage statistics**: current cluster allocation and historical GPU/NPU-hours filtered by date, member, server, and device model, with a copyable text report.
- **Administration → Storage & volumes**: pool free space and user home/work volumes, with deletion for idle volumes.

## Upgrade, back up, or uninstall

For an upgrade, put the target execution node into maintenance mode and wait for its queued, starting, and running tasks to finish or stop. Other nodes can continue running jobs. A control-only host has no execution-node check. On the control host, upgrade `main` or export a report for a worker:

```bash
sudo tenonctl upgrade --config cluster.yaml --host main
sudo tenonctl maintenance-report --config cluster.yaml --host main \
  --target compute-a --output /tmp/tenon-maintenance.json
```

Copy the report to `compute-a` through your administrative connection, then run:

```bash
sudo tenonctl upgrade --config cluster.yaml --host compute-a \
  --maintenance-reports /tmp/tenon-maintenance.json
```

A worker upgrade requires a report for that worker only, with a matching cluster configuration and a node observation at most 60 seconds old. The installer also checks the worker's live local state and repeats the checks immediately before stopping services. Export a fresh report for each upgrade and remove the copy afterward.

When an interruption is acceptable, add `--allow-active-tasks` to `upgrade` and to `maintenance-report` if the worker has active tasks at export time. Keep the target in maintenance mode. LXCFS package or service configuration changes still require workloads using its resource views to stop.

Back up the database, `.env`, node keys, `metrics-history/`, registry state, allocation records, and data volumes together. Uninstall requires every execution node to be in maintenance mode with no active tasks. For worker uninstall, export `maintenance-report` without `--target` and pass that report to `uninstall --maintenance-reports`. Uninstall stops Compose and removes module-owned host setup while preserving user data and pre-existing resources.
