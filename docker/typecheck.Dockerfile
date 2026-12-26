# syntax=docker/dockerfile:1
# What the type checker reads: every dependency the workspace names. No service
# image carries them all, and installing them at each run of the gate would
# take minutes, so they are a layer of their own that is built again only when
# a pyproject.toml or uv.lock changes. Our own packages are not in it; the gate
# mounts the tree and the checker reads them from there.

FROM python:3.14-slim-trixie

ENV UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/

WORKDIR /deps
COPY --parents pyproject.toml uv.lock core/pyproject.toml backends/*/pyproject.toml services/*/pyproject.toml ./

# tensorrt-cu13-libs is 3.9 GB of shared objects with no Python in it; the
# checker reads TensorRT from the stubs in backends/tensorrt/typings.
RUN --mount=type=cache,target=/root/.cache/uv uv venv /opt/venv \
 && uv sync --frozen --no-install-workspace --all-packages \
        --extra cpu --group base-intel --group test --group typecheck \
        --no-install-package tensorrt-cu13-libs

WORKDIR /w
ENTRYPOINT ["basedpyright"]
