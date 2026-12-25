# Composed production image: the host plus every extension its tree pins.
#
# One image carries N extensions, so deploying one never replaces another.
#
# Compose builds each wheel from the pinned commit and writes the lock that
# names them, before it invokes this build. The runtime refuses to boot unless
# the lock exactly matches the enabled set.

# The host image, by digest: compose.yml passes the one CI built in its run.
# The default has no shell or users, so a build without it fails.
ARG HQ_IMAGE=scratch
# uv, ast-grep and typos at the releases mise.toml pins, installed by mise from
# mise.lock, which refuses a download whose checksum differs from it (as the
# host image's tools stage does, with the same mise). mise.toml reads Go's
# release from go.mod, so mise cannot load it without that file.
FROM python:3.15-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS tools
COPY --from=ghcr.io/jdx/mise:2026.12.16@sha256:56408e625c655ac0a9ae581fbfc88f986ac84c2493baa4ece90601d526d872e9 /usr/local/bin/mise /usr/local/bin/mise
ENV MISE_TRUSTED_CONFIG_PATHS=/tools
WORKDIR /tools
COPY mise.toml mise.lock go.mod ./
RUN mise install uv ast-grep typos \
    && install -D "$(mise which uv)" /opt/bin/uv \
    && install -D "$(mise which ast-grep)" /opt/bin/ast-grep \
    && install -D "$(mise which typos)" /opt/bin/typos

# The installer uses the same Python ABI as HQ.
FROM python:3.15-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS installer-base
COPY --from=tools /opt/bin/uv /usr/local/bin/uv
# The extension check's scan and spelling check of a package's source
# (tools/pipeline/check-plugin.sh), which Compose runs in this base. The
# installer stage after it ships only /install, so the runtime never holds them.
COPY --from=tools /opt/bin/ast-grep /opt/bin/typos /usr/local/bin/
# Every wheel an installer of this base installs carries its bytecode, as the
# host's own packages do: the image is read-only to the account HQ runs as.
ENV UV_COMPILE_BYTECODE=1

FROM installer-base AS installer

# The wheels, and "<sha256>  <filename>" lines, one per wheel. A
# file, not a build argument: the build log prints each RUN with its arguments
# expanded, and the log is public. The directory rather than a *.whl pattern,
# so a composition of no extensions copies as plainly as one of several. A
# candidate names the directory its wheels were staged in.
ARG STAGED=build/composition
COPY ${STAGED}/ /tmp/plugin/

# Each wheel installs from a hashed requirements file built from the digests
# its staging recorded, so uv refuses a wheel that differs. A wheel present
# in the build context but absent from the digest list fails the count check
# rather than being installed unverified. No wheels and no digests is the host
# alone, and installs nothing.
RUN set -eu; \
    awk 'NF { \
        if (NF != 2 || length($1) != 64 || $1 !~ /^[0-9a-f]+$/) exit 1; \
        print "/tmp/plugin/" $2 " --hash=sha256:" $1 }' /tmp/plugin/digests > /tmp/plugin/requirements.txt; \
    expected=$(grep -c . /tmp/plugin/requirements.txt || true); \
    found=$(find /tmp/plugin -maxdepth 1 -type f -name '*.whl' | wc -l); \
    test "$expected" -eq "$found"; \
    mkdir -p /install; \
    if [ "$expected" -gt 0 ]; then \
      uv pip install --quiet --python /usr/local/bin/python --prefix /install \
        --no-cache --no-deps --require-hashes -r /tmp/plugin/requirements.txt; \
    fi

# The host with the extensions installed, which a release and a candidate share.
FROM ${HQ_IMAGE} AS extended
ARG SEVERINO_HQ_PLUGIN_REFERENCES
USER root
COPY --from=installer /install /usr/local
RUN ! command -v pip && ! python -c 'import pip'
ENV SEVERINO_HQ_PLUGINS=${SEVERINO_HQ_PLUGIN_REFERENCES}

# An image composed from a local checkout (`mise run image:compose`): no
# commit names its wheels, so admission is off and no lock ships.
FROM extended AS candidate
ENV SEVERINO_HQ_REQUIRE_PLUGIN_ADMISSION=0
# The extensions may bring assets of their own, so the host image's are
# collected again with them, under the settings set above, and written over
# the host's tree only where they differ.
RUN sh composition/collectstatic.sh
USER severino

# The release, the default target.
FROM extended
# The commit this composition was built from: a pull request's head where
# its composition is promoted, whose deployment records the commit on main
# it releases.
ARG HQ_REVISION
LABEL org.opencontainers.image.revision=${HQ_REVISION}
COPY --chown=severino:severino build/composition/plugin-lock.json /opt/severino/plugin-lock.json
# The extensions this composition removed on purpose. Only a deploy reads it:
# production refuses an image that drops an extension it runs unless it is
# named here (controller/host/extensions.go).
COPY build/composition/plugin-retired.json /opt/severino/plugin-retired.json
RUN test -s /opt/severino/plugin-lock.json \
    && test -s /opt/severino/plugin-retired.json
# The automation worker's image this release runs, by digest: Compose passes
# the one CI built in the same run, and signs it beside this composition. It lands in the root-owned tree a release
# installs (AutomationImage, controller/host/layout.go), and the release's
# deploy verifies and pulls it. Required, so every release pins one.
ARG RUNNER_IMAGE
RUN [ -n "${RUNNER_IMAGE}" ] || { echo "RUNNER_IMAGE names the automation worker's image this release pins" >&2; exit 1; } \
    && mkdir -p /app/deploy/automation \
    && printf "%s\n" "${RUNNER_IMAGE}" > /app/deploy/automation/image

ENV SEVERINO_HQ_REQUIRE_PLUGIN_ADMISSION=1 \
    SEVERINO_HQ_PLUGIN_LOCK=/opt/severino/plugin-lock.json \
    SEVERINO_HQ_REVISION=${HQ_REVISION}
# Collected again under the release's settings, as the candidate's is.
RUN sh composition/collectstatic.sh
USER severino
