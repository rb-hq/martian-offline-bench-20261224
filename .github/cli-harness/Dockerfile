FROM node:22-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends python3 ca-certificates curl && rm -rf /var/lib/apt/lists/*
RUN npm install -g @openai/codex@0.180.0 @anthropic-ai/claude-code@2.1.358
ARG TARGETARCH
ARG INSTALL_COPILOT=0
ARG COPILOT_VERSION=1.0.129
RUN if [ "$INSTALL_COPILOT" = 1 ]; then test "$TARGETARCH" = amd64 && curl -fsSL "https://github.com/github/copilot-cli/releases/download/v${COPILOT_VERSION}/copilot-linux-x64.tar.gz" -o /tmp/copilot.tar.gz && echo 'b505a3226876543e5f24a20fe00916b80ece8d349a78e7ab6d37dcb368bddf87  /tmp/copilot.tar.gz' | sha256sum -c - && tar -xzf /tmp/copilot.tar.gz -C /usr/local/bin copilot && rm /tmp/copilot.tar.gz && copilot --version; fi
RUN useradd -m -s /bin/bash reviewer || true
USER 1000:1000
