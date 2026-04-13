FROM python:3.11-slim

WORKDIR /app

# Install Xvfb, VNC, noVNC (for headful browser streaming via noVNC)
RUN apt-get update && apt-get install -y --no-install-recommends \
    xvfb \
    x11vnc \
    novnc \
    websockify \
    && rm -rf /var/lib/apt/lists/*

# Bootstrap pip, then install uv
RUN python3 -m pip install --upgrade pip \
    && pip install uv

# Install Node.js and @playwright/mcp
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y nodejs \
    && npm install -g @playwright/mcp@0.0.53 \
    && rm -rf /var/lib/apt/lists/*

COPY backend/ ./backend/
RUN uv pip install --system -e ./backend

ENV PYTHONPATH=/app
ENV DISPLAY=:99

EXPOSE 8000 6080
CMD ["bash", "-c", "Xvfb :99 -screen 0 1920x1080x24 & sleep 1 && x11vnc -display :99 -forever -shared -rfbport 5900 -bg && websockify --web=/usr/share/novnc 6080 localhost:5900 & sleep 1 && uvicorn backend.src.main:app --host 0.0.0.0 --port 8000"]
