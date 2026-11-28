ARG PYTHON_IMAGE=python:3.12.12-slim-bookworm
FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    DJANGO_SETTINGS_MODULE=tenon_control.settings.base \
    TENON_DATA=/var/lib/tenon \
    TENON_SKILL_DIRECTORY=/opt/tenon/skills/tenon \
    UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    PATH=/opt/venv/bin:$PATH
WORKDIR /opt/tenon
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home tenon \
    && install -d -o 10001 -g 10001 /var/lib/tenon
COPY packages/contracts/ packages/contracts/
COPY packages/control/ packages/control/
COPY packages/node/ packages/node/
COPY packages/installer/ packages/installer/
COPY modules/ modules/
COPY pyproject.toml uv.lock ./
COPY skills/ skills/
RUN pip install --no-cache-dir uv==0.13.8 \
    && uv sync --locked --no-dev --no-editable \
      --package tenon-control \
      --package tenon-auth-local --package tenon-transport-local \
      --package tenon-transport-reverse-ssh --package tenon-entry-local \
      --package tenon-entry-controller-forward --package tenon-notify-pushplus \
      --package tenon-notify-inapp \
    && rm -rf /root/.cache/uv
USER 10001:10001
EXPOSE 8000
CMD ["gunicorn", "tenon_control.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2"]
