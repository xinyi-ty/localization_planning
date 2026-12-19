FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive

RUN sed -i 's/archive.ubuntu.com/mirrors.tuna.tsinghua.edu.cn/g; s/security.ubuntu.com/mirrors.tuna.tsinghua.edu.cn/g' /etc/apt/sources.list.d/ubuntu.sources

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

ENV RUSTUP_DIST_SERVER=https://rsproxy.cn \
    RUSTUP_UPDATE_ROOT=https://rsproxy.cn/rustup \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8
RUN curl --proto '=https' --tlsv1.2 -sSf https://rsproxy.cn/rustup-init.sh \
    | sh -s -- -y --profile minimal --default-toolchain stable
ENV PATH=/root/.cargo/bin:$PATH
RUN printf '[source.crates-io]\nreplace-with = "rsproxy-sparse"\n\n[source.rsproxy-sparse]\nregistry = "sparse+https://rsproxy.cn/index/"\n\n[net]\ngit-fetch-with-cli = true\n' > /root/.cargo/config.toml

# 1) 预缓存常见公共依赖（含 regex / serde / tempfile 等通用版本）
RUN mkdir -p /tmp/warmup/src && echo "pub fn warmup() {}" > /tmp/warmup/src/lib.rs && printf '[package]\nname = "warmup"\nversion = "0.1.0"\nedition = "2021"\n\n[dependencies]\nquick-xml = "0.37"\nzip = { version = "0.6", default-features = false, features = ["deflate"] }\nbase64 = "0.22"\nchrono = "0.4"\nflate2 = "1"\nhex = "0.4"\nserde = { version = "1", features = ["derive"] }\nserde_json = "1"\nserial_test = "3"\nsha1 = "0.10"\nroxmltree = "0.20"\nroxmltree18 = { package = "roxmltree", version = "0.18" }\nunidecode = "0.3"\ntempfile = "3"\nregex = "1"\nhmac = "0.12"\ndata-encoding = "2"\nlazy_static = "1.4"\nrand = "0.8"\nthiserror = "1.0"\nunicode-normalization = "0.1"\nxml-rs = "0.8"\nxmltree = "0.10"\n' > /tmp/warmup/Cargo.toml \
    && cd /tmp/warmup && cargo fetch && rm -rf /tmp/warmup

# 2) 按数据集实际 Cargo.lock 精确预缓存全部锁定版本（含 yanked 的 serde 1.0.229 等）
COPY warmup_locks/ /tmp/warmup_locks/
RUN for d in /tmp/warmup_locks/*; do \
        echo "=== cargo fetch --locked: $(basename "$d") ==="; \
        (cd "$d" && cargo fetch --locked); \
    done && rm -rf /tmp/warmup_locks

RUN rustc --version && cargo --version

WORKDIR /workspace
