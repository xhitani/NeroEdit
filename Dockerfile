
FROM ubuntu:24.04

# Install Deno from the official image
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1

# System dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    python3 \
    python3-pip \
    python3-numpy \
    fonts-dejavu-core \
    ca-certificates \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies, including yt-dlp EJS support
COPY requirements.txt .

RUN pip3 install --break-system-packages --no-cache-dir \
    -r requirements.txt \
    "yt-dlp[default]"

# Copy application files
COPY edit.py /app/edit.py
COPY app.py /app/app.py

# Copy the complete FFmpeg skill, including scripts and internal modules
COPY ffmpeg-skill/ /opt/ffmpeg-skill/

# Create data directories
RUN mkdir -p /data/input /data/output /data/music

EXPOSE 5000

CMD ["python3", "/app/app.py"]
