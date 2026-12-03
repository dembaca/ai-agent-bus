# Spike #532: Mistral Vibe CLI as a harness, in a container (README.md here).
# Build context is the repository root (run.sh does it); Dockerfile.dockerignore
# lets only mcp/'s dependency files and sources in. No secret is ever copied in.
FROM python:3.12-slim-bookworm

ARG VIBE_VERSION=3.2.0
ENV DEBIAN_FRONTEND=noninteractive PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN apt-get update \
 && apt-get install -y --no-install-recommends git curl ca-certificates socat jq less vim-tiny procps \
 && rm -rf /var/lib/apt/lists/*

# uv for the bus's MCP server, as the plugin starts it; Vibe from PyPI, pinned.
RUN pip install uv==0.9.5 "mistral-vibe==${VIBE_VERSION}"

# The named volume mounts at ~/.vibe; a new volume takes this directory's owner, so the login can write.
RUN useradd -m -s /bin/bash vibe \
 && mkdir -p /home/vibe/.vibe/skills && chown -R vibe:vibe /home/vibe/.vibe
# The MCP server's environment lives outside the (read-only) repo mount: the plugin's
# command (uv run --locked --directory /repo/mcp ...) finds it through UV_PROJECT_ENVIRONMENT.
ENV UV_PROJECT_ENVIRONMENT=/opt/bus-venv UV_CACHE_DIR=/opt/uv-cache
COPY mcp/pyproject.toml mcp/uv.lock mcp/README.md /opt/bus-mcp/
COPY mcp/src /opt/bus-mcp/src
RUN uv sync --locked --directory /opt/bus-mcp --no-install-project \
 && chown -R vibe:vibe /opt/bus-venv /opt/uv-cache

COPY dev/vibe/entrypoint.sh /usr/local/bin/vibe-entrypoint
COPY dev/vibe/open-url.sh /usr/local/bin/vibe-open-url
COPY dev/vibe/mcp-server.toml /usr/local/share/vibe-bus-mcp.toml
RUN chmod 0755 /usr/local/bin/vibe-entrypoint /usr/local/bin/vibe-open-url
USER vibe
WORKDIR /repo
ENTRYPOINT ["vibe-entrypoint"]
CMD ["bash"]
