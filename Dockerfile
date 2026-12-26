FROM python:3.12-slim
# PR #387 library needs: git (pip install from fork), Node.js + playwright-core + Chromium (BotGuard sidecar, required for every chat request)
RUN apt-get update \
 && apt-get install -y --no-install-recommends git nodejs npm chromium fonts-liberation ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN mkdir -p /opt/botguard && cd /opt/botguard && npm install --no-audit --no-fund playwright-core@^1.66.0 \
 && chmod -R a+rX /opt/botguard
ENV GEMINI_BOTGUARD_NODE_PATH=/opt/botguard/node_modules \
    GEMINI_BOTGUARD_CHROME=/usr/bin/chromium \
    HOME=/tmp
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
CMD ["python", "server.py"]
