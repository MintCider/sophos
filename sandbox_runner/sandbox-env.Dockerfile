FROM ghcr.io/astral-sh/uv:0.6 AS uv_bin

FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PATH="/opt/venv/bin:/usr/local/bin:/usr/bin:/bin"

RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    ca-certificates \
    curl \
    ffmpeg \
    fontconfig \
    fonts-wqy-zenhei \
    git \
    jq \
    nodejs \
    npm \
    poppler-utils \
    python3 \
    python3-venv \
    ripgrep \
    unzip \
    zip \
    && fc-cache -fv \
    && rm -rf /var/lib/apt/lists/*

COPY --from=uv_bin /uv /uvx /usr/local/bin/

RUN python3 -m venv /opt/venv \
    && uv pip install --python /opt/venv/bin/python --no-cache \
        pillow \
        numpy \
        matplotlib \
        pandas \
        openpyxl \
        httpx \
        beautifulsoup4 \
        lxml

RUN printf "font.sans-serif : WenQuanYi Zen Hei, DejaVu Sans\naxes.unicode_minus : False\n" > /etc/matplotlibrc

RUN /usr/sbin/groupadd -g 1000 sandbox \
    && /usr/sbin/useradd -u 1000 -g 1000 -m -s /bin/bash sandbox \
    && mkdir -p /workspace /sophos/files \
    && chown 1000:1000 /workspace

USER 1000:1000
WORKDIR /workspace
CMD ["sleep", "infinity"]
