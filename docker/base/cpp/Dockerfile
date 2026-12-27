FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive

ARG APT_MIRROR=""
RUN if [ -n "$APT_MIRROR" ]; then \
        sed -i "s|archive.ubuntu.com|${APT_MIRROR}|g; s|security.ubuntu.com|${APT_MIRROR}|g" /etc/apt/sources.list.d/ubuntu.sources; \
    fi

RUN apt-get -o Acquire::Retries=5 update && apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
    ca-certificates \
    curl \
    build-essential \
    cmake \
    make \
    ninja-build \
    libgtest-dev \
    libgmock-dev \
    libssl-dev \
    libicu-dev \
    zlib1g-dev \
    nlohmann-json3-dev \
    git \
    patch \
    python3 \
    tmux \
    asciinema \
    && rm -rf /var/lib/apt/lists/*

ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

RUN g++ --version && cmake --version

WORKDIR /workspace
