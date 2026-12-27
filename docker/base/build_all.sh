#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
USE_CN_MIRRORS="${USE_CN_MIRRORS:-0}"
DATASET_DIR="${HARBOR_DATASET_DIR:-${REPO_ROOT}/harbor_dataset}"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --cn-mirrors)
            USE_CN_MIRRORS=1
            shift
            ;;
        --dataset)
            if [[ $# -lt 2 ]]; then
                echo "Missing directory argument for --dataset" >&2
                exit 2
            fi
            DATASET_DIR="$2"
            shift 2
            ;;
        *)
            echo "Unknown option: $1 (supported: --cn-mirrors, --dataset <dir>)" >&2
            exit 2
            ;;
    esac
done

WARMUP_DIR="${SCRIPT_DIR}/rust/warmup_locks"
cleanup() {
    rm -rf "${WARMUP_DIR}"
}
trap cleanup EXIT

prepare_rust_warmup_locks() {
    local rust_tasks="${DATASET_DIR}/Python_to_Rust"
    if [[ ! -d "${rust_tasks}" ]]; then
        echo "Missing Python_to_Rust dataset directory: ${rust_tasks}" >&2
        exit 1
    fi
    rm -rf "${WARMUP_DIR}"
    mkdir -p "${WARMUP_DIR}"
    python3 - "${rust_tasks}" "${WARMUP_DIR}" << 'PYEOF'
from pathlib import Path
import re
import shutil
import sys

tasks_root = Path(sys.argv[1])
out_root = Path(sys.argv[2])
test_header = re.compile(r"^\s*\[\[test\]\]\s*(?:#.*)?$")
section_header = re.compile(r"^\s*\[")

def strip_test_targets(text: str) -> str:
    kept: list[str] = []
    skipping = False
    for line in text.splitlines(keepends=True):
        if skipping:
            if section_header.match(line) and not test_header.match(line):
                skipping = False
                kept.append(line)
            continue
        if test_header.match(line):
            skipping = True
            continue
        kept.append(line)
    return "".join(kept).rstrip() + "\n"

count = 0
for task_dir in sorted(p for p in tasks_root.iterdir() if p.is_dir()):
    target = task_dir / "environment" / "target_project"
    toml = target / "Cargo.toml"
    lock = target / "Cargo.lock"
    if not (toml.is_file() and lock.is_file()):
        continue
    dst = out_root / task_dir.name
    (dst / "src").mkdir(parents=True, exist_ok=True)
    (dst / "Cargo.toml").write_text(strip_test_targets(toml.read_text(encoding="utf-8")), encoding="utf-8", newline="\n")
    shutil.copy2(lock, dst / "Cargo.lock")
    (dst / "src" / "lib.rs").write_text("pub fn warmup() {}\n", encoding="utf-8", newline="\n")
    count += 1

if count == 0:
    raise SystemExit(f"No Rust Cargo.toml/Cargo.lock pairs found under {tasks_root}")
print(f"Prepared {count} Rust warmup lock manifests from {tasks_root}")
PYEOF
}

COMMON_ARGS=()
PYTHON_ARGS=()
RUST_ARGS=()
if [[ "${USE_CN_MIRRORS}" == "1" ]]; then
    COMMON_ARGS+=(--build-arg "APT_MIRROR=mirrors.tuna.tsinghua.edu.cn")
    PYTHON_ARGS+=(--build-arg "PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple")
    RUST_ARGS+=(
        --build-arg "RUSTUP_DIST_SERVER=https://rsproxy.cn"
        --build-arg "RUSTUP_UPDATE_ROOT=https://rsproxy.cn/rustup"
        --build-arg "RUSTUP_INIT_URL=https://rsproxy.cn/rustup-init.sh"
        --build-arg "CRATES_SPARSE_INDEX=sparse+https://rsproxy.cn/index/"
    )
fi

for lang in python cpp java csharp rust; do
    echo "=== Building repo-trans-base-${lang}:latest ==="
    EXTRA_ARGS=("${COMMON_ARGS[@]}")
    if [[ "${lang}" == "python" ]]; then
        EXTRA_ARGS+=("${PYTHON_ARGS[@]}")
    elif [[ "${lang}" == "rust" ]]; then
        prepare_rust_warmup_locks
        EXTRA_ARGS+=("${RUST_ARGS[@]}")
    fi
    docker build "${EXTRA_ARGS[@]}" -t "repo-trans-base-${lang}:latest" "${SCRIPT_DIR}/${lang}"
    if [[ "${lang}" == "rust" ]]; then
        rm -rf "${WARMUP_DIR}"
    fi
done
echo "=== All 5 repo-trans base images built successfully! ==="
