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
    build-essential \
    pkg-config \
    libssl-dev \
    python3 \
    tmux \
    asciinema \
    && rm -rf /var/lib/apt/lists/*

ARG RUSTUP_DIST_SERVER=""
ARG RUSTUP_UPDATE_ROOT=""
ARG RUSTUP_INIT_URL="https://sh.rustup.rs"
ARG CRATES_SPARSE_INDEX=""
ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8
RUN if [ -n "$RUSTUP_DIST_SERVER" ]; then export RUSTUP_DIST_SERVER; fi \
    && if [ -n "$RUSTUP_UPDATE_ROOT" ]; then export RUSTUP_UPDATE_ROOT; fi \
    && curl --proto '=https' --tlsv1.2 -sSf "$RUSTUP_INIT_URL" \
        | sh -s -- -y --profile minimal --default-toolchain stable
ENV PATH=/root/.cargo/bin:$PATH
RUN if [ -n "$CRATES_SPARSE_INDEX" ]; then \
        printf '[source.crates-io]\nreplace-with = "mirror"\n\n[source.mirror]\nregistry = "%s"\n\n[net]\ngit-fetch-with-cli = true\n' "$CRATES_SPARSE_INDEX" > /root/.cargo/config.toml; \
    else \
        printf '[net]\ngit-fetch-with-cli = true\n' > /root/.cargo/config.toml; \
    fi

# 1) Pre-cache common crates (regex, serde, tempfile, etc.)
RUN mkdir -p /tmp/warmup/src && echo "pub fn warmup() {}" > /tmp/warmup/src/lib.rs && printf '[package]\nname = "warmup"\nversion = "0.1.0"\nedition = "2021"\n\n[dependencies]\nquick-xml = "0.37"\nzip = { version = "0.6", default-features = false, features = ["deflate"] }\nbase64 = "0.22"\nchrono = "0.4"\nflate2 = "1"\nhex = "0.4"\nserde = { version = "1", features = ["derive"] }\nserde_json = "1"\nserial_test = "3"\nsha1 = "0.10"\nroxmltree = "0.20"\nroxmltree18 = { package = "roxmltree", version = "0.18" }\nunidecode = "0.3"\ntempfile = "3"\nregex = "1"\nhmac = "0.12"\ndata-encoding = "2"\nlazy_static = "1.4"\nrand = "0.8"\nthiserror = "1.0"\nunicode-normalization = "0.1"\nxml-rs = "0.8"\nxmltree = "0.10"\n' > /tmp/warmup/Cargo.toml \
    && cd /tmp/warmup && cargo fetch && rm -rf /tmp/warmup

# 2) Pre-cache exact locked crate versions from dataset Cargo.lock files (including yanked versions such as serde 1.0.229)
COPY warmup_locks/ /tmp/warmup_locks/
RUN for d in /tmp/warmup_locks/*; do \
        [ -d "$d" ] || continue; \
        echo "=== cargo fetch --locked: $(basename "$d") ==="; \
        (cd "$d" && cargo fetch --locked); \
    done && rm -rf /tmp/warmup_locks

RUN rustc --version && cargo --version

WORKDIR /workspace
