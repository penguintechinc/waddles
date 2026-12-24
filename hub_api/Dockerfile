# hub-api -- Quart control-plane service (Task 0.5 scaffold).
#
# Multi-stage, rootless. Base digest reused from the other python:3.13-slim-bookworm
# Dockerfile (already pinned in this repo -- devops-containers.md forbids
# inventing a second one for the same python:3.13-slim-bookworm tag).
FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3 AS builder
WORKDIR /app

COPY hub_api/requirements.txt .
# pip download cache mount (id waddles-pip-v<CACHE_EPOCH>): used ONLY for this `--require-hashes`
# install, so every wheel that can enter the shared cache is hash-verified. Bump CACHE_EPOCH
# (workflow build-arg, repo variable ALPHA_CACHE_EPOCH) to abandon the cache.
ARG CACHE_EPOCH=1
# (DL3042 below: the pip cache is a BuildKit cache mount, used only with --require-hashes)
# hadolint ignore=DL3042
RUN --mount=type=cache,id=waddles-pip-hub-api-v${CACHE_EPOCH},target=/root/.cache/pip,sharing=locked \
    pip install --require-hashes -r requirements.txt

# flask_core (libs/flask_core) is a real installable package (setup.py) --
# pip install it directly rather than sys.path surgery at runtime. Every one of its runtime
# dependencies (libs/flask_core/requirements.in) is already in hub_api/requirements.txt and was
# installed above with --require-hashes, so flask_core itself goes in with --no-deps (nothing is
# resolved from the network) and --no-build-isolation (isolation would fetch setuptools
# unhashed). setuptools comes from the hash-locked hub_api/build-tools/requirements.txt and is
# removed again so it never ships. scripts/ci/check-dockerfile-pip-hashes.py enforces all of it.
COPY hub_api/build-tools/requirements.txt /tmp/build-tools-requirements.txt
COPY libs/flask_core /app/libs/flask_core
RUN pip install --no-cache-dir --require-hashes -r /tmp/build-tools-requirements.txt && \
    pip install --no-cache-dir --no-deps --no-build-isolation /app/libs/flask_core && \
    pip uninstall -y setuptools && \
    rm -f /tmp/build-tools-requirements.txt

# wasm-tools -- `services/bundle_component_validator.py`'s WIT world
# conformance check (`wasm-tools component wit --json`) on every vendor
# component upload (spec Sec9.1's INSPECTING state). Pinned exact version +
# SHA256 verification per critical-rules.md Dependency Pinning ("Build
# tools, SDKs, compilers: pin to exact version with SHA256 hash"); fetched
# from the upstream bytecodealliance GitHub release, never apt (no Debian
# package exists). Multi-arch: this Dockerfile's own multi-arch contract
# (devops.md) selects the matching tarball by `dpkg --print-architecture`.
ARG WASM_TOOLS_VERSION=1.259.0
# pipefail so a failed upstream stage of a piped RUN fails the build (DL4006)
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
      amd64) wt_arch=x86_64; wt_sha256=3e9b374b4c7715b771b69bf0d65a337990ed4546ec5e97e01c0ff587dfc52160 ;; \
      arm64) wt_arch=aarch64; wt_sha256=9e1644f3841f2b783dd8af82de054667388e46689806fba4909ed45f3182800f ;; \
      *) echo "unsupported architecture: $arch" >&2; exit 1 ;; \
    esac; \
    url="https://github.com/bytecodealliance/wasm-tools/releases/download/v${WASM_TOOLS_VERSION}/wasm-tools-${WASM_TOOLS_VERSION}-${wt_arch}-linux.tar.gz"; \
    python3 -c "import urllib.request; urllib.request.urlretrieve('${url}', '/tmp/wasm-tools.tar.gz')"; \
    echo "${wt_sha256}  /tmp/wasm-tools.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/wasm-tools.tar.gz -C /tmp; \
    install -m 0755 "/tmp/wasm-tools-${WASM_TOOLS_VERSION}-${wt_arch}-linux/wasm-tools" /usr/local/bin/wasm-tools; \
    rm -rf /tmp/wasm-tools.tar.gz "/tmp/wasm-tools-${WASM_TOOLS_VERSION}-${wt_arch}-linux"

FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3
WORKDIR /app

# OS-package CVE fix: exact pin of Debian bookworm security release for
# linux-pam (CVE-2025-6020), libzstd1 (CVE-2026-124851), zlib1g (CVE-2026-85091),
# glibc (CVE-2026-136270), util-linux (CVE-2026-53613), and shadow (CVE-2026-150246)
# (trivy HIGH gate). Drop once base digest is rebuilt upstream.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpam-modules=1.5.2-6+deb12u3 \
    libpam-modules-bin=1.5.2-6+deb12u3 \
    libpam-runtime=1.5.2-6+deb12u3 \
    libpam0g=1.5.2-6+deb12u3 \
    libzstd1=1.5.4+dfsg2-5+deb12u1 \
    zlib1g=1:1.2.13.dfsg-1+deb12u1 \
    libc-bin=2.36-9+deb12u15 \
    libc6=2.36-9+deb12u15 \
    bsdutils=1:2.38.1-5+deb12u4 \
    libblkid1=2.38.1-5+deb12u4 \
    libmount1=2.38.1-5+deb12u4 \
    libsmartcols1=2.38.1-5+deb12u4 \
    libuuid1=2.38.1-5+deb12u4 \
    mount=2.38.1-5+deb12u4 \
    util-linux=2.38.1-5+deb12u4 \
    util-linux-extra=2.38.1-5+deb12u4 \
    login=1:4.13.1+dfsg1-0+deb12u1 \
    passwd=1:4.13.1+dfsg1-0+deb12u1 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=builder /usr/local/lib/python3.13/site-packages /usr/local/lib/python3.13/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

COPY hub_api/app.py hub_api/config.py hub_api/bootstrap.py hub_api/healthcheck.py hub_api/telemetry.py ./
COPY hub_api/blueprints ./blueprints
COPY hub_api/routers ./routers
COPY hub_api/openapi ./openapi
COPY hub_api/services ./services
COPY hub_api/grpc_internal ./grpc_internal
COPY hub_api/cli ./cli
# bootstrap.py's ScriptDirectory call only ever statically parses this
# directory's revision/down_revision graph -- it never executes alembic/
# env.py (see bootstrap.py's module docstring for why that matters in this
# process). script.py.mako/alembic.ini/tests are revision-authoring/CI-only,
# not needed at runtime.
COPY alembic/versions ./alembic/versions

EXPOSE 8204
# Internal-only gRPC listener (waddles.hub.internal.v1) -- ClusterIP +
# CiliumNetworkPolicy-scoped to svc-ingest/svc-process/svc-action, see
# k8s/helm/waddlebot/templates/hub-api-grpc-networkpolicy.yaml.
EXPOSE 50204
HEALTHCHECK --interval=30s --timeout=3s --retries=3 \
  CMD python3 healthcheck.py || exit 1

RUN mkdir -p /var/log/waddlebotlog \
    && groupadd -r appuser && useradd -r -g appuser -m appuser \
    && chown -R appuser:appuser /app /var/log/waddlebotlog

# Remove base image's own bundled pip + ensurepip wheel: pip vendors an
# outdated msgpack (GHSA-6v7p-g79w-8964) and pkg_resources/setuptools
# (CVE-2025-47273) that the upstream python:3.13-slim-bookworm rebuild
# hasn't picked up yet. Neither pip nor its vendor tree is imported by
# any service at runtime (installs happen at build time via uv/pip
# above), so removing them is a real fix, not a suppression.
RUN rm -rf /usr/local/lib/python3.13/site-packages/pip \
    /usr/local/lib/python3.13/site-packages/pip-*.dist-info \
    /usr/local/lib/python3.13/ensurepip

USER appuser

CMD ["hypercorn", "app:app", "--bind", "0.0.0.0:8204"]
