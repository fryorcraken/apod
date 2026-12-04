# Agent pod image: Claude Code + opencode + git, gh and a few tools, run as uid 1000 ("agent"). Nothing
# else: toolchains go in your own image on top of it (docs/guides.md#mounts-network-and-images).
# Build: apod images rebuild   (or: podman build -t apod ~/src/rad/apod)
FROM registry.fedoraproject.org/fedora:43

# nodejs is 22 on Fedora 43 (opencode needs it).
RUN dnf install -y git gh jq ripgrep python3 nodejs npm which procps-ng findutils \
        less curl tar gzip unzip diffutils \
    && dnf clean all

RUN useradd -m -u 1000 -d /home/agent agent

# The clients go last, behind a changing ARG, so a build reuses the cached layers above but always
# fetches the latest Claude Code and opencode. `apod images rebuild` sets it to the current time;
# a plain `podman build` reuses the cached install unless you pass --build-arg CLIENTS_REV=$(date +%s).
ARG CLIENTS_REV=0
# Claude Code native binary, copied out of root's home so a mounted /home/agent can't hide it.
RUN echo "clients rev $CLIENTS_REV" >/dev/null \
    && curl -fsSL https://claude.ai/install.sh | bash \
    && cp -L /root/.local/bin/claude /usr/local/bin/claude \
    && rm -rf /root/.local /root/.claude /root/.claude.json

# opencode 2.x is published as @opencode/cli (opencode-ai stopped at 1.x).
RUN npm install -g @opencode/cli && npm cache clean --force

# Binaries live in the image; update by rebuilding.
ENV DISABLE_AUTOUPDATER=1

USER agent
WORKDIR /home/agent
