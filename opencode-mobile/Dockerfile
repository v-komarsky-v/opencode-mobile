ARG BUILD_ARCH=amd64
FROM ghcr.io/home-assistant/${BUILD_ARCH}-base-debian:bookworm

LABEL \
    org.opencontainers.image.title="Home Assistant Add-on: OpenCode Mobile" \
    org.opencontainers.image.description="Mobile-first Chat Web UI for the OpenCode CLI in Home Assistant Ingress (ACP + optional Terminal tab)." \
    org.opencontainers.image.licenses="MIT"

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

ARG BUILD_ARCH=amd64
ARG TTYD_VERSION=1.7.7
ARG HA_CLI_VERSION=4.32.0

RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    ca-certificates \
    curl \
    git \
    jq \
    less \
    locales \
    nano \
    openssh-client \
    procps \
    python3 \
    python3-aiohttp \
    python3-pip \
    python3-yaml \
    ripgrep \
    sqlite3 \
    tmux \
    tzdata \
    unzip \
    wget \
    && sed -i -e 's/# en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen \
    && locale-gen \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# HOME is overridden to /data/home by the s6 cont-init and service scripts.
ENV LANG=en_US.UTF-8 \
    LANGUAGE=en_US:en \
    LC_ALL=en_US.UTF-8 \
    HOME=/root \
    PATH="/usr/local/bin:${PATH}"

# Install ttyd for optional local-only Terminal tab fallback (proxied behind the web service)
RUN case "${BUILD_ARCH}" in \
        amd64) TTYD_ARCH="x86_64" ;; \
        aarch64) TTYD_ARCH="aarch64" ;; \
        *) echo "Unsupported architecture: ${BUILD_ARCH}" && exit 1 ;; \
    esac \
    && curl -fsSL "https://github.com/tsl0922/ttyd/releases/download/${TTYD_VERSION}/ttyd.${TTYD_ARCH}" -o /usr/local/bin/ttyd \
    && chmod +x /usr/local/bin/ttyd

# Install Official Home Assistant CLI (`ha`)
RUN curl -fsSL "https://github.com/home-assistant/cli/releases/download/${HA_CLI_VERSION}/ha_${BUILD_ARCH}" -o /usr/local/bin/ha \
    && chmod +x /usr/local/bin/ha

# Install the pinned OpenCode CLI (`opencode`), the ACP backend of this add-on
ARG OPENCODE_VERSION=2.5.1

RUN case "${BUILD_ARCH}" in \
        amd64) OC_ARCH="x64" ;; \
        aarch64) OC_ARCH="arm64" ;; \
        *) echo "Unsupported architecture: ${BUILD_ARCH}" && exit 1 ;; \
    esac \
    && curl -fsSL "https://opencode.ai/files/bin/${OPENCODE_VERSION}/opencode-linux-${OC_ARCH}.tar.gz" -o /tmp/opencode.tgz \
    && tar -xzf /tmp/opencode.tgz -C /usr/local/bin opencode \
    && chmod +x /usr/local/bin/opencode \
    && rm -f /tmp/opencode.tgz \
    && opencode --version

# Copy the mobile web app + ACP bridge
COPY app/ /opt/opencode-mobile/

# Copy s6-overlay init scripts, services, and helper binaries
COPY rootfs/ /

RUN chmod +x \
        /etc/cont-init.d/00-setup-opencode.sh \
        /etc/services.d/web/run \
        /etc/services.d/web/finish \
        /etc/services.d/ttyd/run \
        /etc/services.d/ttyd/finish \
        /usr/local/bin/ha-api \
        /usr/local/bin/prepare-ttyd-ui \
        /usr/local/bin/terminal-entrypoint \
    && for extra in /usr/local/bin/render-opencode-config; do \
        if [ -f "${extra}" ]; then chmod +x "${extra}"; fi; \
    done \
    && ( /usr/local/bin/prepare-ttyd-ui || true )

WORKDIR /homeassistant
