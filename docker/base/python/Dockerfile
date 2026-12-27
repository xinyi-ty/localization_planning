FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive

ARG APT_MIRROR=""
RUN if [ -n "$APT_MIRROR" ]; then \
        sed -i "s|archive.ubuntu.com|${APT_MIRROR}|g; s|security.ubuntu.com|${APT_MIRROR}|g" /etc/apt/sources.list.d/ubuntu.sources; \
    fi

RUN apt-get -o Acquire::Retries=5 update && apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    patch \
    python3 \
    python3-pip \
    python3-venv \
    python-is-python3 \
    tmux \
    asciinema \
    && rm -rf /var/lib/apt/lists/*

ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1

ARG PIP_INDEX_URL=""
RUN python -m pip install --break-system-packages --no-cache-dir \
    ${PIP_INDEX_URL:+-i "$PIP_INDEX_URL"} \
    "pytest==9.2.0" emoji

RUN python --version && python -m pytest --version

WORKDIR /workspace
