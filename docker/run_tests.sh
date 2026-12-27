#!/usr/bin/env bash
set -euo pipefail

language=$1
shift
# probe runs only the compile or test-collection phase to surface build diagnostics before execution.
mode="${1:-full}"
if [[ "$mode" == "probe" ]]; then
    shift
fi

run() {
    local phase=$1 status
    shift
    printf '\n[%s] %s\n' "$phase" "$*"
    "$@" || {
        status=$?
        printf '[%s] command failed with exit code %s\n' "$phase" "$status" >&2
        exit "$status"
    }
}

# Project mount is read-only; build outputs and caches are discarded when the container exits.
run "prepare_workspace" cp -a /target_project/. /workspace/
case "$language" in
    Python)
        run "collect_tests" python -B -m pytest --collect-only "$@"
        [[ "$mode" == "probe" ]] && exit 0
        run "run_tests" python -B -m pytest -o junit_family=xunit1 --junitxml=.public-results.xml "$@"
        run "save_report" cp .public-results.xml /test_logs/
        ;;
    Java)
        run "compile" mvn -B -o -ntp test-compile
        [[ "$mode" == "probe" ]] && exit 0
        run "run_tests" mvn -B -o -ntp surefire:test
        run "save_report" cp --parents target/surefire-reports/TEST-*.xml /test_logs/
        ;;
    'C#')
        run "compile" dotnet build TargetTests.csproj --source /root/.nuget/packages
        [[ "$mode" == "probe" ]] && exit 0
        run "run_tests" dotnet test TargetTests.csproj --no-build \
            --logger 'trx;LogFileName=results.trx' --results-directory .public-results
        run "save_report" cp --parents .public-results/results.trx /test_logs/
        ;;
    'C++')
        run "configure" cmake -S . -B build -G Ninja
        run "compile" cmake --build build --parallel 2
        [[ "$mode" == "probe" ]] && exit 0
        run "run_tests" ctest --test-dir build --output-on-failure
        run "save_report" cp --parents build/results.xml /test_logs/
        ;;
    Rust)
        run "compile" cargo test --offline --test public_batch --no-run
        [[ "$mode" == "probe" ]] && exit 0
        run "list_tests" bash -c 'cargo test --offline --test public_batch -- --list --format=terse > /test_logs/.public-list.txt'
        run "run_tests" cargo test --offline --test public_batch -- --test-threads=1
        ;;
    *)
        printf 'unsupported target language: %s\n' "$language" >&2
        exit 2
        ;;
esac
