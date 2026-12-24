FROM node:22-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends python3 ca-certificates && rm -rf /var/lib/apt/lists/*
RUN npm install -g @openai/codex@0.180.0 @anthropic-ai/claude-code@2.1.358
RUN useradd -m -s /bin/bash reviewer || true
USER 1000:1000
