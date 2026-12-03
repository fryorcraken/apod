# Agent pod image: Claude Code + opencode + gh, Node + pnpm, Rust, run as uid 1000 ("agent").
# Build: podman build -t apod ~/src/rad/apod
FROM registry.fedoraproject.org/fedora:43

# nodejs is 22 on Fedora 43. gcc and friends are the linker and C/C++ compilers Rust crates build with.
RUN dnf install -y git gh jq ripgrep python3 nodejs npm which procps-ng findutils \
        less curl tar gzip unzip diffutils \
        gcc gcc-c++ make cmake pkgconf-pkg-config openssl-devel \
    && dnf clean all

RUN useradd -m -u 1000 -d /home/agent agent

# Claude Code native binary, copied out of root's home so a mounted /home/agent can't hide it.
RUN curl -fsSL https://claude.ai/install.sh | bash \
    && cp -L /root/.local/bin/claude /usr/local/bin/claude \
    && rm -rf /root/.local /root/.claude /root/.claude.json

# opencode 2.x is published as @opencode/cli (opencode-ai stopped at 1.x).
RUN npm install -g @opencode/cli pnpm && npm cache clean --force

# Rust stable, under /opt so a mounted home can't hide it. The toolchains belong to agent, so
# `rustup target add` and `rustup component add` work in a pod (until it ends); CARGO_HOME is the
# home's, so the registry cache and `cargo install` persist with it.
ENV RUSTUP_HOME=/opt/rustup PATH=/opt/cargo/bin:$PATH
RUN mkdir -p /opt/rustup /opt/cargo && chown agent:agent /opt/rustup /opt/cargo
USER agent
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
        | CARGO_HOME=/opt/cargo sh -s -- -y --no-modify-path --profile minimal \
            --default-toolchain stable --component rustfmt,clippy \
    && rustup set auto-self-update disable
ENV CARGO_HOME=/home/agent/.cargo

# Binaries live in the image; update by rebuilding.
ENV DISABLE_AUTOUPDATER=1

WORKDIR /home/agent
