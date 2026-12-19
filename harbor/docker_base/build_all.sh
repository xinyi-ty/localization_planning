#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

for lang in python cpp java csharp rust; do
    echo "=== Building repo-trans-base-${lang}:latest ==="
    docker build -t "repo-trans-base-${lang}:latest" "${SCRIPT_DIR}/${lang}"
done
echo "=== All 5 repo-trans base images built successfully! ==="
