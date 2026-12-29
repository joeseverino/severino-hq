# Severino HQ: homelab container image.
# Multi-stage: build wheel deps and the controller binary, then a slim runtime
# as a non-root user.

# Every stage pins its base by digest; Renovate bumps it on these lines.

# The build tools, Go and uv, at the releases mise.toml pins: mise installs
# each from mise.lock and refuses a download whose checksum differs from it.
# mise.toml reads Go's release from go.mod, so mise loads neither without it.
# mise is the release min_version names, from its image by digest
# (lint:toolchain holds the tag to min_version).
FROM python:3.15-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS tools
COPY --from=ghcr.io/jdx/mise:2026.12.21@sha256:8eef8038d0896623077a810dd6bfd9cf8056a7534f672d5569565f6ab3d3d9da /usr/local/bin/mise /usr/local/bin/mise
ENV MISE_TRUSTED_CONFIG_PATHS=/tools
WORKDIR /tools
COPY mise.toml mise.lock go.mod ./
RUN mise install go uv \
    && cp -a "$(mise where go)" /opt/go \
    && install -D "$(mise which uv)" /opt/bin/uv


# uv and the lock, which the web image's dependencies and the worker's are
# each installed from.
FROM python:3.15-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS locked
COPY --from=tools /opt/bin/uv /usr/local/bin/uv
# The cache mount and /install are different filesystems, so files are copied.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /build
COPY pyproject.toml uv.lock ./


FROM locked AS build
# The export is complete and hashed: nothing resolves, and a file that differs
# from the lock is refused. Every package installs from a wheel, since the
# stage carries no compiler: --only-binary fails the build on a package with
# none. pycparser is left out: only cffi's binding builder reads it, and the
# build deletes that builder below.
# HQ is English only (LANGUAGE_CODE, no LocaleMiddleware), so Django's other
# locales are deleted. The locale package and `en` stay: Django reads formats
# and LANG_INFO from them.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv export --locked --no-default-groups --no-emit-project --no-emit-package pycparser \
        --format requirements-txt --output-file /tmp/hq-runtime.txt > /dev/null \
    && uv pip install --python /usr/local/bin/python --prefix /install \
        --require-hashes --no-deps --only-binary :all: -r /tmp/hq-runtime.txt \
    && find /install/lib -type d -path '*/site-packages/django/*locale/*' -prune ! -name en -exec rm -rf {} +
# Django's apps and database backends HQ never loads are deleted: neither uv
# nor Django installs part of a package. A contrib app stays when
# INSTALLED_APPS names it, and sites because auth's forms and views import it;
# a backend stays when it is SQLite's or the base it builds on. The admin
# modules of the apps that stay register with the admin, which is not
# installed, so they go too. image:verify:django imports what stays and names
# anything left that HQ does not load.
RUN find /install/lib/python*/site-packages/django/contrib -mindepth 1 -maxdepth 1 \
        -type d ! -name __pycache__ \
        ! -name auth ! -name contenttypes ! -name messages ! -name sessions \
        ! -name sites ! -name staticfiles -exec rm -rf {} + \
    && find /install/lib/python*/site-packages/django/db/backends -mindepth 1 -maxdepth 1 \
        -type d ! -name __pycache__ ! -name base ! -name sqlite3 -exec rm -rf {} + \
    && find /install/lib/python*/site-packages/django/contrib \
        \( -path '*/__pycache__/admin.*.pyc' -o -name admin.py \) -delete
# The same for the other packages: the tests and benchmarks they ship; cffi's
# Python package, which builds bindings, where the bindings HQ runs (argon2's)
# load only its compiled backend, _cffi_backend; python-multipart's old
# `multipart` name, which starlette does not use; and pydantic.v1, the legacy
# API pydantic itself reaches only for a type defining __get_validators__,
# which nothing installed defines. image:verify:packages holds each reason and
# names any top-level module left that HQ does not load.
RUN find /install/lib/python*/site-packages -mindepth 2 -maxdepth 2 -type d \
        \( -name tests -o -name benchmarks \) -exec rm -rf {} + \
    && rm -rf /install/lib/python*/site-packages/cffi /install/lib/python*/site-packages/multipart \
        /install/lib/python*/site-packages/pydantic/v1 /install/bin/cffi-gen-src


# The controller, the root secret renderer, the receiver of a server whose
# Caddy HQ manages and the host's own program, one static binary each: CGO off,
# -trimpath, so the runtime image carries no Go toolchain and the binaries no
# build paths. Their Go is mise's, the release go.mod's toolchain line names.
FROM tools AS controller
ENV PATH=/opt/go/bin:$PATH \
    CGO_ENABLED=0 \
    GOTOOLCHAIN=local \
    GOFLAGS=-mod=readonly
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY controller/ controller/
# hq-host deploys only what its source repository's compose workflow signed,
# so it is told that repository here, from the source the image is labeled with.
ARG HQ_SOURCE=""
RUN go build -trimpath -ldflags='-s -w -buildid=' -o /out/hq-controller ./controller/cmd/hq-controller \
    && go build -trimpath -ldflags='-s -w -buildid=' -o /out/hq-secrets ./controller/cmd/hq-secrets \
    && go build -trimpath -ldflags='-s -w -buildid=' -o /out/hq-edge ./controller/cmd/hq-edge \
    && go build -trimpath -ldflags="-s -w -buildid= -X github.com/joeseverino/severino-hq/controller/host.BuildSource=${HQ_SOURCE#https://github.com/}" \
        -o /out/hq-host ./controller/cmd/hq-host


# The inbound-events Worker's bundle as HQ's host runs it (deploy/workerd),
# as worker:deploy builds it for Cloudflare, and the runtime it runs in there:
# the workerd its tests run in, which npm checks against the lock. The bundle
# ships in this image's tree and workerd in the runner's, which the setup
# copies it from, since every check of a host reads the tree whole.
# Its node is mise's, from mise.lock; no install script runs. Node's own
# build links libatomic, which the slim base leaves out.
FROM tools AS local-worker
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && mise install node
WORKDIR /tools/worker
COPY worker/package.json worker/package-lock.json ./
RUN mise exec node -- npm ci --ignore-scripts --no-audit --no-fund
COPY worker/tsconfig.json worker/wrangler.jsonc ./
COPY worker/public/ public/
COPY worker/src/ src/
RUN mise exec node -- ./node_modules/.bin/wrangler deploy --dry-run --outdir /bundle >/dev/null \
    && install -D -m 0644 /bundle/index.js /out/index.js \
    && install -m 0755 node_modules/@cloudflare/workerd-linux-*/bin/workerd /out/workerd


# The automation worker's dependencies: the runner group alone, from the same
# lock, complete, hashed and installed from wheels without resolving, as the
# build stage's.
FROM locked AS runner-build
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/*
RUN --mount=type=cache,target=/root/.cache/uv \
    uv export --locked --no-default-groups --only-group runner --no-emit-project \
        --format requirements-txt --output-file /tmp/runner.txt > /dev/null \
    && uv pip install --python /usr/local/bin/python --prefix /install \
        --require-hashes --no-deps --only-binary :all: -r /tmp/runner.txt
# The Ansible collections hq_runner/collections.yml pins, by the ansible-galaxy
# just installed: each at its commit, with no dependency resolved (the file
# names them all, and resolving asks Galaxy). They land in the prefix the
# runner stage copies whole, where the worker alone looks (hq_runner/ansible.py,
# COLLECTIONS). So the image's signature and SBOM cover them, and a run fetches
# nothing.
COPY hq_runner/collections.yml /build/
RUN purelib=$(python -c 'import sysconfig; print(sysconfig.get_path("purelib", vars={"base": "/install"}))') \
    && ANSIBLE_HOME=/tmp/ansible PYTHONPATH="$purelib" /install/bin/ansible-galaxy collection install \
        --no-deps --requirements-file /build/collections.yml --collections-path /install/share/ansible/collections \
    && rm -rf /tmp/ansible


# The automation worker (hq_runner), an image of its own: CI builds this
# stage beside the web image, and a release pins it (deploy/automation/image).
# It carries ansible-runner, the ansible-playbook it runs, the collections it
# ships, the ssh and git a run's connections and checkout need, and the events
# Worker's workerd, none of which the web image holds.
# hq-host runs it as the web account, which the bridge's peer check admits,
# and ssh refuses to run for an account with no passwd entry. Its home is
# /tmp, the scratch tmpfs and the one place its read-only root lets it write:
# a task on the worker itself (connection local, delegate_to localhost) keeps
# its module under ~/.ansible/tmp, and Ansible finds ~ from the passwd entry.
FROM python:3.15-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS runner
# As the runtime stage's: Debian's fixes since the base was built, keyed on
# the release dates of its archives.
ARG DEBIAN_SECURITY_RELEASE=
RUN python -m pip uninstall --yes pip \
    && groupadd --system --gid 10001 severino \
    && useradd  --system --uid 10001 --gid severino \
                --home /tmp --shell /usr/sbin/nologin severino \
    && apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends ca-certificates git openssh-client \
    && rm -rf /var/lib/apt/lists/*
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONHASHSEED=random
COPY --from=runner-build /install /usr/local
# The events Worker's runtime, which the setup gives the host (deploy/ansible).
COPY --from=local-worker /out/workerd /opt/workerd/workerd
WORKDIR /app
# Its tests ship with it, as the web image's do, so its smoke runs in it.
COPY hq_runner/ /app/hq_runner/
COPY hq_bridge/ /app/hq_bridge/
# The bounds it holds a report to (hq_runner/contract.py).
COPY controller/api/hq-controller.openapi.json /app/controller/api/
RUN PYTHONHASHSEED=0 python -m compileall -q --invalidation-mode unchecked-hash hq_runner hq_bridge
USER severino
ENTRYPOINT ["python", "-m", "hq_runner"]


FROM python:3.15-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS runtime

# Non-root user. UID/GID 10001 to be predictable in volume permissions.
# `apt-get upgrade` applies Debian security fixes published after the base
# image was last rebuilt; the image scan fails on any fixed HIGH/CRITICAL.
# The release dates of Debian's archives key this layer, so a build cache
# reuses it only until Debian publishes a fix.
ARG DEBIAN_SECURITY_RELEASE=
#
# No package manager at runtime. Dependencies come from the build stage, and
# the composition installs extension wheels in a stage of its own
# (composition/Dockerfile), so pip here would only be code nothing runs:
# its vendored libraries still count against the image in a scan.
#
# The controller speaks SSH in process, so no OpenSSH client ships.
RUN python -m pip uninstall --yes pip \
    && groupadd --system --gid 10001 severino \
    && useradd  --system --uid 10001 --gid severino \
                --home /app --shell /usr/sbin/nologin severino \
    && apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONHASHSEED=random \
    DJANGO_SETTINGS_MODULE=hq.config.settings \
    SEVERINO_DATABASE_PATH=/data/severino.sqlite3 \
    SEVERINO_MEDIA_ROOT=/media \
    SEVERINO_EXPORTS_ROOT=/exports \
    DJANGO_STATIC_ROOT=/static \
    SEVERINO_DESIGN_GALLERY=/usr/local/share/hq/design-gallery.json
# Every thread's stack to stderr on SIGABRT, a fault or a fatal error: a
# rehearsal still waiting for ready at its deadline signals it, so its log
# shows where the boot stood.
ENV PYTHONFAULTHANDLER=1
# One heap for every thread. By default glibc gives threads heaps of their own,
# up to eight a CPU, and each keeps the largest work it held: a request runs on
# a thread of its own, so page after page fills them all, to allocate in
# parallel what Python's one running thread seldom does. The thresholds are held
# because glibc otherwise raises them to the largest buffer freed (mallopt(3)),
# which for Brotli is about 8 MB, and stops handing memory back below it. Held,
# a buffer of 1 MB or more is mapped alone and returned when freed; the trim
# threshold is twice that, glibc's own ratio.
ENV GLIBC_TUNABLES=glibc.malloc.arena_max=1:glibc.malloc.mmap_threshold=1048576:glibc.malloc.trim_threshold=2097152

# Install Python deps from the build stage.
COPY --from=build /install /usr/local
# The controller hq-host starts in a container of this image.
COPY --from=controller /out/hq-controller /usr/local/bin/hq-controller

WORKDIR /app
# The controller's source is the controller stage's input: its programs are
# copied in built, and HQ never reads the source. The worker's source is the
# runner stage's, whose image the web process never runs, and the test of the two together needs both.
# The toolchain and dependency
# manifests and locks are the tools and build stages' inputs in the same way.
# The host playbook's Molecule scenarios run from a checkout.
COPY --exclude=controller --exclude=hq_runner --exclude=tests/test_interrupted_runs.py --exclude=deploy/ansible/molecule --exclude=mise.toml --exclude=mise.lock --exclude=pyproject.toml --exclude=uv.lock . /app
# The renderer root runs on the host. It ships in the root-run tree, beside
# the units that name it, which hq-host copies out of the signed image: the
# host's copy is the image's, byte for byte, and checked daily like every script.
# The receiver is there for an administrator to install on a server from.
COPY --from=controller /out/hq-secrets /out/hq-edge /out/hq-host /app/deploy/bin/
# The bundle of the events Worker this host runs for its senders, beside its
# config, which the root-run tree carries to the host as it carries the units.
COPY --from=local-worker /out/index.js /app/deploy/workerd/

# The image carries what a start would otherwise make: the collected, hashed
# and compressed assets in /static, the Design page's gallery, and the
# application's bytecode. Each is root's and read-only to the account HQ runs
# as, like the source it comes from, so a start collects and compiles nothing.
#
# The gallery is every shared part drawn once from the component catalog,
# which is test code the web process never imports, after the assets are
# collected so its addresses are the hashed ones. It is written outside /app,
# where image:verify:tree holds every file to the checkout.
#
# Bytecode is validated by nothing at run time (unchecked-hash): the source
# beside it cannot change in an image, and a timestamp would make the bytes
# depend on when the build ran. The hash seed is fixed for this step so they
# cannot depend on it either. Tests compile when a gate runs them.
#
# The settings refuse to load without a signing key. Collecting signs nothing,
# so the key exists for this step alone. The storage writes every asset
# readable by the serving account (STORAGES in hq/config/settings.py), which
# image:verify:assets holds.
RUN DJANGO_SECRET_KEY="$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')" \
        python manage.py collectstatic --noinput --clear --verbosity 0 \
    && DJANGO_SECRET_KEY="$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')" \
        python -W ignore manage.py design_gallery \
    && PYTHONHASHSEED=0 python -m compileall -q --invalidation-mode unchecked-hash \
        -x '/tests/' hq hq_sdk

# `docker run IMAGE hq-trial`: the example homelab, for whoever runs it alone.
RUN printf '#!/bin/sh\nexec python -m hq.config.trial "$@"\n' > /usr/local/bin/hq-trial && chmod 0755 /usr/local/bin/hq-trial

# Mounted volumes; create empty so the container can boot before a host mount.
# Each socket's directory, and the spool, are this account's alone: a volume first mounted
# there takes that owner and mode, and HQ refuses to serve from anything wider.
# Made after every step that runs HQ, and refused if one left a file there: a
# new volume starts as a copy of the image's directory, so a file a root step
# wrote would be root's in the volume, where HQ's account cannot write it.
RUN mkdir -p /data /media /exports /spool /run/hq-web /run/hq-bridge /run/hq-automation-bridge /run/hq-events-bridge \
    && left="$(find /data /media /exports /spool /run/hq-web /run/hq-bridge /run/hq-automation-bridge /run/hq-events-bridge -mindepth 1)" \
    && if [ -n "$left" ]; then echo "A build step left files in HQ's volumes: $left" >&2; exit 1; fi \
    && chown -R severino:severino /data /media /exports /spool /run/hq-web /run/hq-bridge /run/hq-automation-bridge /run/hq-events-bridge \
    && chmod 0700 /spool /run/hq-web /run/hq-bridge /run/hq-automation-bridge /run/hq-events-bridge

# This image is the composition of no extensions, a release a host installs:
# admission is on, against a lock that admits none, and nothing was retired. A
# composition writes its own lock and retired list over these
# (composition/Dockerfile).
ENV SEVERINO_HQ_REQUIRE_PLUGIN_ADMISSION=1 \
    SEVERINO_HQ_PLUGIN_LOCK=/opt/severino/plugin-lock.json
COPY <<EOF /opt/severino/plugin-lock.json
{"schema_version": 1, "host": "severino-hq", "plugins": []}
EOF
COPY <<EOF /opt/severino/extension-lock.json
{"schema_version": 1, "host": "severino-hq", "extensions": []}
EOF
COPY <<EOF /opt/severino/plugin-retired.json
[]
EOF
# The automation worker's image this release runs, by the digest its push
# reported (mise-tasks/image/build). It is in the root-owned tree a release
# installs (AutomationImage, controller/host/layout.go), and a deploy verifies
# and pulls it before anything live is held. A build that pushed none names
# none, which hq-host refuses. The last layer, so its digest, which every
# commit's labels change, rebuilds nothing else, and the image's own creation
# time, which hq-host orders releases by, is this build's and no cached layer's.
ARG RUNNER_IMAGE=""
COPY <<EOF /app/deploy/automation/image
${RUNNER_IMAGE}
EOF

USER severino
EXPOSE 8000

# One process, which serves Uvicorn's server itself: the agent limits
# (hq/platform/application/agent_limits.py) are counted in it. The module
# says where it listens and with which options, and serves only a database
# the release phase migrated (`manage.py release`, which the host runs in a
# container of its own before each web: controller/host/web.go).
CMD ["python", "-m", "hq.config.serve"]

# The check is the static controller binary already in the image: no
# interpreter or shell per check. It asks the server's probe socket
# (hq/config/serve.py PROBE_SOCKET), so it reads this container's health
# even while another web accepts on the same port.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["/usr/local/bin/hq-controller", "ready", "unix:/run/hq-web/ready.sock", "http://127.0.0.1:8000/health/ready/"]

# Which commit this image is, and where it lives, for HQ to read about itself:
# the same two values the build stamps as OCI labels, which a container shows
# its host but not its own process. Last, so a new commit rebuilds only this.
ARG HQ_SOURCE=""
ARG HQ_REVISION=""
ENV SEVERINO_HQ_SOURCE=${HQ_SOURCE} \
    SEVERINO_HQ_REVISION=${HQ_REVISION}
