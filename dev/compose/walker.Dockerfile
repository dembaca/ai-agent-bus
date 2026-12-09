# The walker of the quick start profile (compose.quickstart.yml, smoke row 13, #634): a
# throwaway host with the MCP server of this checkout installed as a host installs it, from
# mcp/uv.lock (the server refuses a start whose installed packages differ from its lock), and
# a user of its own whose home the user database names, where `choirbus join` writes.
# The base is the console image's build stage, pinned by digest. Built from the repository
# root:  docker compose build walker
FROM python:3.13-slim@sha256:1b5c0692836eae9b028cc352d7146872f36939aa1fb0de24d3ef6df307b956c9
WORKDIR /src
RUN pip install --no-cache-dir uv==0.13.9
COPY mcp/pyproject.toml mcp/uv.lock mcp/README.md ./mcp/
COPY mcp/src ./mcp/src
# the mcp wheel force-includes the bus skill (as in console/server/Dockerfile)
COPY skills/choirbus/SKILL.md ./skills/choirbus/SKILL.md
ENV UV_PROJECT_ENVIRONMENT=/venv
RUN uv sync --directory mcp --frozen --no-dev --no-editable && rm -rf /src
RUN useradd --create-home --uid 1000 walker
USER walker
WORKDIR /home/walker
ENTRYPOINT ["/venv/bin/python", "/walk/walk.py"]
