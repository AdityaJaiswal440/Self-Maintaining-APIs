# Optional engine container image for host-mounted runs (`-v "$PWD:$PWD" -w "$PWD"`).
# Host-visible paths ensure `--host-workdir "$PWD"` works seamlessly alongside sibling L2 sandboxes.
FROM python:3.11-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /opt/patchwright
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY registry ./registry

RUN uv sync --locked --no-dev --no-editable \
    && ln -s /opt/patchwright/.venv/bin/patchwright /usr/local/bin/patchwright

ENTRYPOINT ["patchwright"]
CMD ["--help"]
