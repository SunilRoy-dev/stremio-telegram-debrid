FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/home/user/.local/bin:${PATH}"

# Install compilation packages for tgcrypto and ffmpeg/ffprobe for multi-part HLS stitching
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    gcc \
    python3-dev \
    git \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Set up a non-root user named "user" with UID 1000 (required by Hugging Face Spaces)
RUN useradd -m -u 1000 user

WORKDIR /app
RUN chown user:user /app

# Copy dependency specifications and install them globally
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Persistent data (SQLite cache + wizard config) lives here - mount a volume on /app/data
RUN mkdir -p /app/data && chown user:user /app/data
VOLUME ["/app/data"]

# Copy application files and change ownership to the non-root user
COPY --chown=user:user . .

# Switch to the non-root user
USER user

# Expose port (Hugging Face Spaces runs on 7860)
EXPOSE 7860

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; port = os.getenv('PORT', '7860'); urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=4).read()" || exit 1

# Run uvicorn as PID 1 (via exec) for clean SIGTERM shutdown; optional AUTO_UPDATE fails open with a warning
CMD ["sh", "-c", "if [ \"$AUTO_UPDATE\" = \"true\" ]; then echo 'Auto-update enabled. Cloning latest code...'; rm -rf /tmp/app && if git clone --depth=1 \"${GITHUB_REPO_URL:-https://github.com/SunilRoy-dev/stremio-telegram-debrid.git}\" /tmp/app; then cp -r /tmp/app/* . && rm -rf /tmp/app && pip install --no-cache-dir --user -r requirements.txt || echo 'Warning: pip install during AUTO_UPDATE failed'; else echo 'Warning: AUTO_UPDATE clone failed, continuing with existing code'; rm -rf /tmp/app; fi; fi; exec uvicorn addon:app --host 0.0.0.0 --port \"${PORT:-7860}\" --timeout-keep-alive 300 --timeout-graceful-shutdown 10"]
