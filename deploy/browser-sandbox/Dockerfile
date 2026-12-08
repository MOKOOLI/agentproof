# AgentProof browser-worker base image.
# This image is a build artifact, not a complete hosted deployment.
# Run one untrusted browser job per disposable container/VM; see README.md.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \\
    PYTHONUNBUFFERED=1 \\
    PIP_NO_CACHE_DIR=1 \\
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \\
    HOME=/tmp/agentproof-home \\
    XDG_CACHE_HOME=/tmp/agentproof-cache \\
    XDG_CONFIG_HOME=/tmp/agentproof-config \\
    TMPDIR=/tmp

WORKDIR /opt/agentproof

# Playwright's bundled Node runtime requires libatomic even before its
# browser dependency installer can run on the slim Debian base image.
RUN apt-get update \\
    && apt-get install -y --no-install-recommends libatomic1 \\
    && rm -rf /var/lib/apt/lists/*

# Install the pinned project dependency range and Chromium system dependencies.
# For reproducible production builds, resolve and pin the resulting image digest
# and Python dependency lockfile in the deployment pipeline.
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN python -m pip install --upgrade pip \\
    && python -m pip install '.[browser,postgres]' \\
    && python -m playwright install --with-deps chromium \\
    && groupadd --gid 10001 agentproof \\
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin agentproof \\
    && chmod -R a+rX /ms-playwright /opt/agentproof

USER 10001:10001
WORKDIR /home/agentproof

# The deployment must supply the trusted worker composition command.
# Deliberately no default command: a generic worker entrypoint is not yet wired.
