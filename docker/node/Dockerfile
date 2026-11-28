ARG PYTHON_IMAGE=python:3.12.12-slim-bookworm
ARG DOCKER_CLI_IMAGE=docker:29.1.3-cli
FROM ${DOCKER_CLI_IMAGE} AS docker_cli
FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TENON_DATA=/var/lib/tenon \
    UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    PATH=/opt/venv/bin:$PATH
WORKDIR /opt/tenon
RUN apt-get update && apt-get install -y --no-install-recommends \
    openssh-client ca-certificates curl iproute2 iptables util-linux e2fsprogs fuse3 procps \
    && rm -rf /var/lib/apt/lists/*
COPY --from=docker_cli /usr/local/bin/docker /usr/local/bin/docker
COPY packages/ packages/
COPY modules/ modules/
COPY pyproject.toml uv.lock ./
RUN pip install --no-cache-dir uv==0.13.8 \
    && uv sync --locked --no-dev --no-editable \
      --package tenon-node --package tenon-transport-local \
      --package tenon-transport-reverse-ssh --package tenon-entry-local \
      --package tenon-entry-controller-forward --package tenon-runtime-k3s \
      --package tenon-storage-rawfile --package tenon-registry-zot \
      --package tenon-build-buildkit --package tenon-gpu-nvidia-mps --package tenon-gpu-ascend \
      --package tenon-metrics-host \
    && rm -rf /root/.cache/uv
CMD ["python", "-m", "tenon_node.daemon", "serve", "--config", "/etc/tenon/tenon.yaml"]
