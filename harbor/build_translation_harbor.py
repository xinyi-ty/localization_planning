#!/usr/bin/env python3
"""Convert /home/srp/SRP/localization_planning/dataset into Harbor tasks."""

from __future__ import annotations

import argparse
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DATASET_ROOT = Path("/home/srp/SRP/localization_planning/dataset")
DEFAULT_OUT = Path("/home/srp/SRP/localization_planning/harbor_dataset")
DEFAULT_ISSUES_MD = Path("/home/srp/SRP/localization_planning/问题数据集.md")

SKIP_DIRS = {
    "__pycache__", ".git", ".pytest_cache", ".mypy_cache",
    ".idea", ".vscode", ".codegraph", "bin", "obj", "build", "target",
}
SKIP_FILES = {".DS_Store", "project_structure.txt"}
EXTRA_SKIP_FILES = {
    "Java_to_C#/aegis1980_WifiHotSpot": {
        "HotSpotManager.cs",
        "aegis1980_WifiHotSpot.csproj",
    },
}

TEST_EXTS = {
    "Python": {".py"},
    "Java": {".java"},
    "C#": {".cs"},
    "C++": {".cpp", ".cc", ".cxx", ".c", ".h", ".hpp"},
    "Rust": {".rs"},
}


@dataclass(frozen=True)
class LangSpec:
    slug: str
    base_image: str
    config_file: str
    restore_paths: tuple[str, ...]
    agent_timeout: float
    verifier_timeout: float


LANG_SPECS: dict[str, LangSpec] = {
    "Python": LangSpec(
        slug="python",
        base_image="repo-trans-base-python:latest",
        config_file="pytest.ini",
        restore_paths=("run_tests.sh", "pytest.ini", "requirements.txt"),
        agent_timeout=900.0,
        verifier_timeout=180.0,
    ),
    "Java": LangSpec(
        slug="java",
        base_image="repo-trans-base-java:latest",
        config_file="pom.xml",
        restore_paths=("run_tests.sh", "pom.xml"),
        agent_timeout=900.0,
        verifier_timeout=240.0,
    ),
    "C#": LangSpec(
        slug="csharp",
        base_image="repo-trans-base-csharp:latest",
        config_file="TargetTests.csproj",
        restore_paths=("run_tests.sh", "TargetTests.csproj"),
        agent_timeout=900.0,
        verifier_timeout=240.0,
    ),
    "C++": LangSpec(
        slug="cpp",
        base_image="repo-trans-base-cpp:latest",
        config_file="CMakeLists.txt",
        restore_paths=("run_tests.sh", "CMakeLists.txt"),
        agent_timeout=900.0,
        verifier_timeout=240.0,
    ),
    "Rust": LangSpec(
        slug="rust",
        base_image="repo-trans-base-rust:latest",
        config_file="Cargo.toml",
        restore_paths=("run_tests.sh", "Cargo.toml", "Cargo.lock"),
        agent_timeout=900.0,
        verifier_timeout=240.0,
    ),
}


def load_known_issues(issues_md: Path) -> set[tuple[str, str]]:
    """Parse pair/repo pairs recorded in 问题数据集.md."""
    known: set[tuple[str, str]] = set()
    if not issues_md.is_file():
        return known
    current_pair = ""
    for line in issues_md.read_text(encoding="utf-8").splitlines():
        m_pair = re.match(r"^##\s+(.+?)\s*→\s*(.+?)\s*$", line)
        if m_pair:
            current_pair = f"{m_pair.group(1).strip()}_to_{m_pair.group(2).strip()}"
            continue
        m_repo = re.match(r"^-\s+\*\*`([^`]+)`\*\*", line)
        if m_repo and current_pair:
            known.add((current_pair, m_repo.group(1).strip()))
    return known


def copy_filtered(src: Path, dst: Path, *, extra_skip_rel: set[str] | None = None) -> None:
    """Copy directory tree while skipping cache/dirty files and optional extra relative paths."""
    extra_skip_rel = extra_skip_rel or set()
    for item in src.rglob("*"):
        rel = item.relative_to(src)
        if any(part in SKIP_DIRS or part in SKIP_FILES for part in rel.parts):
            continue
        if rel.as_posix() in extra_skip_rel:
            continue
        target = dst / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif item.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)


def write_lf(path: Path, text: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.replace("\r\n", "\n"), encoding="utf-8", newline="\n")
    if executable:
        path.chmod(0o755)


def find_test_dirs(tgt: Path) -> tuple[list[Path], list[Path]]:
    """Find public_test* directories and original directories inside target_project."""
    pub_dirs = sorted(
        p for p in tgt.rglob("*")
        if p.is_dir()
        and p.name in {"public_test", "public_tests"}
        and not any(part in SKIP_DIRS for part in p.parts)
    )
    orig_dirs = sorted(
        p for p in tgt.rglob("*")
        if p.is_dir()
        and p.name == "original"
        and not any(part in SKIP_DIRS for part in p.parts)
    )
    return pub_dirs, orig_dirs


def has_code_files(dirs: list[Path], exts: set[str]) -> bool:
    for d in dirs:
        for f in d.rglob("*"):
            if f.is_file() and f.suffix in exts and f.name != "__init__.py":
                return True
    return False


def filter_rust_cargo_toml(raw: str, *, keep_original_only: bool) -> str:
    """Filter [[test]] sections in Cargo.toml for public-only or private-only execution."""
    lines = raw.splitlines()
    blocks: list[list[str]] = []
    cur: list[str] = []
    for line in lines:
        if line.strip().startswith("[[test]]"):
            if cur:
                blocks.append(cur)
            cur = [line]
        elif cur and line.strip().startswith("["):
            blocks.append(cur)
            cur = [line]
        else:
            cur.append(line)
    if cur:
        blocks.append(cur)

    kept: list[str] = []
    for blk in blocks:
        header = blk[0].strip() if blk else ""
        if header.startswith("[[test]]"):
            blk_text = "\n".join(blk)
            is_orig = "tests/original/" in blk_text or '"original"' in blk_text
            if keep_original_only and not is_orig:
                continue
            if not keep_original_only and is_orig:
                continue
        kept.extend(blk)
    return "\n".join(kept).rstrip() + "\n"


def make_build_configs(
    target_lang: str,
    tgt_src: Path,
    pub_rels: list[str],
    orig_rels: list[str],
) -> tuple[dict[str, str], dict[str, str], str, str]:
    """Return (env_files, eval_config_files, public_run_cmd, private_run_cmd)."""
    if target_lang == "Python":
        pytest_ini = "[pytest]\npythonpath = . src\naddopts = -q -p no:cacheprovider\n"
        pub_args = " ".join(pub_rels) if pub_rels else "public_tests"
        orig_args = " ".join(orig_rels) if orig_rels else "tests/original"
        pub_cmd = f"python -B -m pytest {pub_args}"
        priv_cmd = f"python -B -m pytest {orig_args}"
        run_sh = f"#!/usr/bin/env bash\nset -euo pipefail\n{pub_cmd}\n"
        return (
            {"pytest.ini": pytest_ini, "run_tests.sh": run_sh},
            {},
            pub_cmd,
            priv_cmd,
        )

    if target_lang == "Java":
        def java_pom(includes: list[str]) -> str:
            inc_xml = "\n".join(f"            <include>{pat}</include>" for pat in includes)
            return f"""<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>localization.translation</groupId>
  <artifactId>translation-target</artifactId>
  <version>1</version>
  <properties>
    <maven.compiler.release>17</maven.compiler.release>
    <project.build.sourceEncoding>UTF-8</project.build.sourceEncoding>
  </properties>
  <dependencies>
    <dependency><groupId>org.junit.jupiter</groupId><artifactId>junit-jupiter</artifactId><version>5.10.2</version><scope>test</scope></dependency>
    <dependency><groupId>org.assertj</groupId><artifactId>assertj-core</artifactId><version>3.25.3</version><scope>test</scope></dependency>
    <dependency><groupId>org.mockito</groupId><artifactId>mockito-core</artifactId><version>5.11.0</version><scope>test</scope></dependency>
    <dependency><groupId>com.fasterxml.jackson.core</groupId><artifactId>jackson-databind</artifactId><version>2.15.2</version></dependency>
    <dependency><groupId>com.google.code.gson</groupId><artifactId>gson</artifactId><version>2.10.1</version></dependency>
    <dependency><groupId>org.dom4j</groupId><artifactId>dom4j</artifactId><version>2.1.4</version></dependency>
    <dependency><groupId>org.json</groupId><artifactId>json</artifactId><version>20240303</version><scope>test</scope></dependency>
    <dependency><groupId>org.wiremock</groupId><artifactId>wiremock</artifactId><version>3.3.1</version><scope>test</scope></dependency>
  </dependencies>
  <build>
    <plugins>
      <plugin>
        <groupId>org.apache.maven.plugins</groupId>
        <artifactId>maven-compiler-plugin</artifactId>
        <version>3.11.0</version>
      </plugin>
      <plugin>
        <groupId>org.apache.maven.plugins</groupId>
        <artifactId>maven-surefire-plugin</artifactId>
        <version>3.2.5</version>
        <configuration>
          <failIfNoTests>true</failIfNoTests>
          <includes>
{inc_xml}
          </includes>
        </configuration>
      </plugin>
    </plugins>
  </build>
</project>
"""
        pub_cmd = "mvn -B -o -ntp test-compile surefire:test"
        priv_cmd = "mvn -B -o -ntp -f pom_private.xml test-compile surefire:test"
        run_sh = f"#!/usr/bin/env bash\nset -euo pipefail\n{pub_cmd}\n"
        return (
            {
                "pom.xml": java_pom(["**/public_tests/**/*.java", "**/public_test/**/*.java"]),
                "run_tests.sh": run_sh,
            },
            {
                "pom_private.xml": java_pom(["**/original/**/*.java"]),
            },
            pub_cmd,
            priv_cmd,
        )

    if target_lang == "C#":
        def csproj(test_dirs: list[str]) -> str:
            globs = ";".join(f"{d}/**/*.cs" for d in test_dirs)
            return f"""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net8.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <IsTestProject>true</IsTestProject>
    <StartupObject>AutoGeneratedProgram</StartupObject>
    <EnableDefaultCompileItems>false</EnableDefaultCompileItems>
  </PropertyGroup>
  <ItemGroup>
    <Compile Include="src/**/*.cs;{globs}" />
    <PackageReference Include="Microsoft.NET.Test.Sdk" Version="17.7.2" />
    <PackageReference Include="xunit" Version="2.5.3" />
    <PackageReference Include="xunit.runner.visualstudio" Version="2.5.3" />
  </ItemGroup>
</Project>
"""
        pub_cmd = "dotnet restore TargetTests.csproj --source /root/.nuget/packages >/dev/null && dotnet test TargetTests.csproj --no-restore"
        priv_cmd = "dotnet restore PrivateTests.csproj --source /root/.nuget/packages >/dev/null && dotnet test PrivateTests.csproj --no-restore"
        run_sh = f"#!/usr/bin/env bash\nset -euo pipefail\n{pub_cmd}\n"
        return (
            {
                "TargetTests.csproj": csproj(pub_rels or ["public_tests"]),
                "run_tests.sh": run_sh,
            },
            {
                "PrivateTests.csproj": csproj(orig_rels or ["tests/original"]),
            },
            pub_cmd,
            priv_cmd,
        )

    if target_lang == "C++":
        def cmake_txt(test_dirs: list[str], suite_name: str) -> str:
            patterns = " ".join(
                f"{d}/*.cpp {d}/*.cc {d}/*.cxx" for d in test_dirs
            )
            return f"""cmake_minimum_required(VERSION 3.16)
project(translation_target LANGUAGES CXX)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

find_package(GTest CONFIG REQUIRED)
find_package(Threads REQUIRED)
find_package(OpenSSL REQUIRED)
find_package(ICU REQUIRED COMPONENTS uc i18n)
find_package(ZLIB REQUIRED)
find_package(nlohmann_json CONFIG REQUIRED)
file(GLOB_RECURSE suite_tests CONFIGURE_DEPENDS {patterns})
file(GLOB_RECURSE production CONFIGURE_DEPENDS src/*.cpp src/*.cc src/*.cxx)
enable_testing()
add_executable({suite_name} ${{suite_tests}} ${{production}})
target_include_directories({suite_name} PRIVATE . src include)
target_link_libraries({suite_name} PRIVATE GTest::gtest_main Threads::Threads OpenSSL::SSL OpenSSL::Crypto ICU::uc ICU::i18n ZLIB::ZLIB nlohmann_json::nlohmann_json)
add_test(NAME {suite_name} COMMAND {suite_name} --gtest_output=xml:${{CMAKE_BINARY_DIR}}/results.xml)
"""
        pub_cmd = "cmake -S . -B build -G Ninja && cmake --build build --parallel 2 && ctest --test-dir build --output-on-failure"
        priv_cmd = "rm -rf build_private && cmake -S . -B build_private -G Ninja && cmake --build build_private --parallel 2 && ctest --test-dir build_private --output-on-failure"
        run_sh = f"#!/usr/bin/env bash\nset -euo pipefail\n{pub_cmd}\n"
        return (
            {
                "CMakeLists.txt": cmake_txt(pub_rels or ["public_tests"], "public_suite"),
                "run_tests.sh": run_sh,
            },
            {
                "CMakeLists_private.txt": cmake_txt(orig_rels or ["tests/original"], "private_suite"),
            },
            pub_cmd,
            priv_cmd,
        )

    if target_lang == "Rust":
        raw_cargo = (tgt_src / "Cargo.toml").read_text(encoding="utf-8")
        pub_cargo = filter_rust_cargo_toml(raw_cargo, keep_original_only=False)
        priv_cargo = filter_rust_cargo_toml(raw_cargo, keep_original_only=True)
        pub_cmd = "cargo test --offline --locked"
        priv_cmd = "cargo test --offline --locked"
        run_sh = f"#!/usr/bin/env bash\nset -euo pipefail\n{pub_cmd}\n"
        return (
            {"Cargo.toml": pub_cargo, "run_tests.sh": run_sh},
            {"Cargo_private.toml": priv_cargo},
            pub_cmd,
            priv_cmd,
        )

    raise ValueError(f"Unsupported target language: {target_lang}")


def render_test_sh(
    task_name: str,
    target_lang: str,
    restore_items: list[str],
    pub_dirs_rel: list[str],
    pub_cmd: str,
    priv_cmd: str,
) -> str:
    restore_str = " ".join(f'"{x}"' for x in restore_items)
    pub_clean_str = " ".join(f'"{x}"' for x in pub_dirs_rel)

    if target_lang == "Java":
        inject_cmd = 'cp -a /tests/private_tests/. /workspace/target_project/ && cp /tests/eval_configs/pom_private.xml /workspace/target_project/pom_private.xml'
    elif target_lang == "C#":
        inject_cmd = 'cp -a /tests/private_tests/. /workspace/target_project/ && cp /tests/eval_configs/PrivateTests.csproj /workspace/target_project/PrivateTests.csproj'
    elif target_lang == "C++":
        inject_cmd = 'cp -a /tests/private_tests/. /workspace/target_project/ && cp /tests/eval_configs/CMakeLists_private.txt /workspace/target_project/CMakeLists.txt'
    elif target_lang == "Rust":
        inject_cmd = 'cp -a /tests/private_tests/. /workspace/target_project/ && cp /tests/eval_configs/Cargo_private.toml /workspace/target_project/Cargo.toml'
    else:
        inject_cmd = 'cp -a /tests/private_tests/. /workspace/target_project/'

    return f"""#!/usr/bin/env bash
set -uo pipefail

mkdir -p /logs/verifier /logs/artifacts
cd /workspace/target_project

# 0. Lock initial baseline commit
BASE_COMMIT=$(git rev-list --max-parents=0 HEAD | tail -n 1)

# 1. Save full agent diff and status
git diff "$BASE_COMMIT" > /logs/artifacts/agent_fix.patch
git status --porcelain > /logs/artifacts/git_status.txt

# 2. Anti-cheat restore of build files and public tests
for path in {restore_str} {pub_clean_str}; do
    git checkout "$BASE_COMMIT" -- "$path" 2>/dev/null || true
done
for test_dir in {pub_clean_str}; do
    if [ -d "$test_dir" ]; then
        git clean -fd -- "$test_dir" 2>/dev/null || true
    fi
done
chmod +x run_tests.sh

# 3. Record effective business-code diff (including newly created files)
python3 - << 'STAGEEOF'
import subprocess
from pathlib import Path

SKIP_DIRS = {{"build", "build_private", "target", "bin", "obj", "__pycache__", ".pytest_cache", ".git", "CMakeFiles"}}
SKIP_EXTS = {{".pyc", ".pyo", ".o", ".obj", ".a", ".so", ".dll", ".exe", ".class", ".jar", ".pdb", ".rlib", ".rmeta", ".d", ".log"}}
out = subprocess.run(["git", "ls-files", "--others", "--exclude-standard"], capture_output=True, text=True).stdout
new_files = []
for rel in out.splitlines():
    rel = rel.strip()
    if not rel:
        continue
    p = Path(rel)
    if any(part in SKIP_DIRS for part in p.parts) or p.suffix.lower() in SKIP_EXTS:
        continue
    if p.is_file():
        new_files.append(rel)
if new_files:
    subprocess.run(["git", "add", "-N", "--", *new_files], check=False)
STAGEEOF

git diff "$BASE_COMMIT" > /logs/verifier/effective_fix.patch
git diff "$BASE_COMMIT" --numstat > /tmp/harbor_numstat.txt

export LANG=C.UTF-8
export LC_ALL=C.UTF-8
export NO_COLOR=1
export TERM=dumb
export MAVEN_OPTS="${{MAVEN_OPTS:-}} -Dstyle.color=never -Djansi.force=false"
export CARGO_TERM_COLOR=never
export PYTEST_ADDOPTS="${{PYTEST_ADDOPTS:-}} --color=no"

# 4. Run public tests (diagnostic)
timeout 120s bash -lc {json.dumps(pub_cmd)} > /logs/verifier/public_test_output.log 2>&1
PUB_EXIT=$?

# 5. Inject hidden private tests and run final evaluation
{inject_cmd}
START_MS=$(python3 -c 'import time; print(int(time.time() * 1000))')
timeout 120s bash -lc {json.dumps(priv_cmd)} > /logs/verifier/private_test_output.log 2>&1
PRIV_EXIT=$?
END_MS=$(python3 -c 'import time; print(int(time.time() * 1000))')
cp /logs/verifier/private_test_output.log /logs/verifier/test_output.log

# 6. Parse logs and emit reward.txt, reward.json, report.json
python3 - "$PRIV_EXIT" "$PUB_EXIT" "$START_MS" "$END_MS" {json.dumps(target_lang)} {json.dumps(task_name)} << 'PARSEEOF'
import json, re, sys
from pathlib import Path

priv_exit = int(sys.argv[1])
pub_exit = int(sys.argv[2])
duration_sec = round(max(0, int(sys.argv[4]) - int(sys.argv[3])) / 1000.0, 3)
lang = sys.argv[5]
task_name = sys.argv[6]

def parse_log(log_text: str, exit_code: int):
    total = passed = failed = skipped = 0
    failed_tests = []
    if lang == "C++":
        gtest_runs = re.findall(r"\\[==========\\]\\s+(\\d+)\\s+tests?\\s+from\\s+\\d+\\s+test\\s+suites?\\s+ran", log_text)
        gtest_pass = re.findall(r"\\[\\s+PASSED\\s+\\]\\s+(\\d+)\\s+tests?", log_text)
        for f in re.findall(r"\\[\\s+FAILED\\s+\\]\\s+([A-Za-z0-9_./]+)", log_text):
            if "." in f and f not in failed_tests:
                failed_tests.append(f)
        if gtest_runs:
            total = sum(int(x) for x in gtest_runs)
            passed = sum(int(x) for x in gtest_pass)
            failed = max(len(failed_tests), max(0, total - passed))
        else:
            m = re.search(r"(\\d+)%\\s+tests\\s+passed,\\s+(\\d+)\\s+tests?\\s+failed\\s+out\\s+of\\s+(\\d+)", log_text)
            if m:
                failed, total = int(m.group(2)), int(m.group(3))
                passed = max(0, total - failed)
    elif lang == "Python":
        for m in re.finditer(r"(\\d+)\\s+(passed|failed|error|errors|skipped)", log_text):
            val, kind = int(m.group(1)), m.group(2)
            if kind == "passed": passed = val
            elif kind in ("failed", "error", "errors"): failed += val
            elif kind == "skipped": skipped = val
        total = passed + failed + skipped
        failed_tests = list(dict.fromkeys(re.findall(r"^FAILED\\s+(\\S+)", log_text, re.M)))
    elif lang == "Rust":
        for m in re.finditer(r"test result:.*?(\\d+)\\s+passed;\\s+(\\d+)\\s+failed;\\s+(\\d+)\\s+ignored", log_text):
            passed += int(m.group(1))
            failed += int(m.group(2))
            skipped += int(m.group(3))
        total = passed + failed + skipped
        failed_tests = list(dict.fromkeys(re.findall(r"^test\\s+(\\S+)\\s+\\.\\.\\.\\s+FAILED", log_text, re.M)))
    elif lang == "Java":
        ms = re.findall(r"Tests run:\\s*(\\d+),\\s*Failures:\\s*(\\d+),\\s*Errors:\\s*(\\d+),\\s*Skipped:\\s*(\\d+)(?!.*-- in)", log_text)
        if not ms:
            ms = re.findall(r"Tests run:\\s*(\\d+),\\s*Failures:\\s*(\\d+),\\s*Errors:\\s*(\\d+),\\s*Skipped:\\s*(\\d+)", log_text)
        if ms:
            run_c, fail_c, err_c, skip_c = (int(x) for x in ms[-1])
            total, failed, skipped = run_c, fail_c + err_c, skip_c
            passed = max(0, total - failed - skipped)
        failed_tests = list(dict.fromkeys(re.findall(r"\\[ERROR\\]\\s+([A-Za-z0-9_.$]+)\\s+--\\s+Time elapsed:.*<<<\\s+(?:FAILURE|ERROR)!", log_text)))
    elif lang == "C#":
        m = re.search(r"Failed:\\s*(\\d+),\\s*Passed:\\s*(\\d+),\\s*Skipped:\\s*(\\d+),\\s*Total:\\s*(\\d+)", log_text)
        if m:
            failed, passed, skipped, total = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
        failed_tests = list(dict.fromkeys(re.findall(r"\\[xUnit\\.net[^\\]]*\\]\\s+(\\S+)\\s+\\[FAIL\\]", log_text)))
    return total, passed, failed, skipped, failed_tests

priv_log = Path("/logs/verifier/private_test_output.log").read_text(encoding="utf-8", errors="replace")
pub_log = Path("/logs/verifier/public_test_output.log").read_text(encoding="utf-8", errors="replace")
p_tot, p_pass, p_fail, p_skip, p_failed = parse_log(priv_log, priv_exit)
pub_tot, pub_pass, pub_fail, pub_skip, _ = parse_log(pub_log, pub_exit)

reward = 1.0 if (priv_exit == 0 and p_tot > 0 and p_fail == 0) else 0.0
timed_out = 1 if priv_exit == 124 else 0
priv_rate = round(p_pass / p_tot, 4) if p_tot > 0 else (1.0 if reward == 1.0 else 0.0)

Path("/logs/verifier/reward.txt").write_text("1\\n" if reward == 1.0 else "0\\n", encoding="utf-8")

numstat_path = Path("/tmp/harbor_numstat.txt")
numstat_out = numstat_path.read_text(encoding="utf-8", errors="replace").strip() if numstat_path.exists() else ""
patched_files = []
added = deleted = 0
for line in numstat_out.splitlines():
    parts = line.split("\\t")
    if len(parts) == 3:
        if parts[0].isdigit(): added += int(parts[0])
        if parts[1].isdigit(): deleted += int(parts[1])
        patched_files.append(parts[2])

reward_metrics = {{
    "reward": reward,
    "private_exit_code": priv_exit,
    "public_exit_code": pub_exit,
    "timed_out": timed_out,
    "duration_sec": duration_sec,
    "private_tests_total": p_tot,
    "private_tests_passed": p_pass,
    "private_tests_failed": p_fail,
    "private_tests_skipped": p_skip,
    "private_pass_rate": priv_rate,
    "public_passed_all": 1 if (pub_exit == 0 and pub_tot > 0 and pub_fail == 0) else 0,
    "public_tests_total": pub_tot,
    "public_tests_passed": pub_pass,
    "public_tests_failed": pub_fail,
    "patch_files_changed": len(patched_files),
    "patch_lines_added": added,
    "patch_lines_deleted": deleted,
}}
Path("/logs/verifier/reward.json").write_text(json.dumps(reward_metrics, indent=2, ensure_ascii=False) + "\\n", encoding="utf-8")

failure_stage = "none" if reward == 1.0 else ("timeout" if timed_out else ("compile_or_setup" if p_tot == 0 else "test_failure"))
report = {{
    "task_name": task_name,
    "target_language": lang,
    "status": "PASS" if reward == 1.0 else ("TIMEOUT" if timed_out else "FAIL"),
    "failure_stage": failure_stage,
    "metrics": reward_metrics,
    "failed_tests": p_failed[:50],
    "patched_files": patched_files,
    "private_output_tail": priv_log.splitlines()[-60:],
}}
Path("/logs/verifier/report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\\n", encoding="utf-8")
PARSEEOF
exit 0
"""


def build_one(pair: str, repo_name: str, repo_dir: Path, out_root: Path, known_issues: set[tuple[str, str]]) -> Path:
    src_lang, target_lang = pair.split("_to_")
    spec = LANG_SPECS[target_lang]
    task_dir = out_root / pair / repo_name
    if task_dir.exists():
        shutil.rmtree(task_dir)

    src_proj = repo_dir / "source_project"
    tgt_proj = repo_dir / "target_project"
    pub_dirs, orig_dirs = find_test_dirs(tgt_proj)
    pub_rels = [d.relative_to(tgt_proj).as_posix() for d in pub_dirs]
    orig_rels = [d.relative_to(tgt_proj).as_posix() for d in orig_dirs]
    has_pub_code = has_code_files(pub_dirs, TEST_EXTS[target_lang])

    env_dir = task_dir / "environment"
    tests_dir = task_dir / "tests"

    # 1. Copy source_project (filtered)
    copy_filtered(src_proj, env_dir / "source_project")

    # 2. Copy public target_project (exclude all original/ dirs & dirty files)
    extra_skip = set(EXTRA_SKIP_FILES.get(f"{pair}/{repo_name}", set()))
    for d in orig_dirs:
        for f in d.rglob("*"):
            extra_skip.add(f.relative_to(tgt_proj).as_posix())
        extra_skip.add(d.relative_to(tgt_proj).as_posix())

    env_tgt = env_dir / "target_project"
    copy_filtered(tgt_proj, env_tgt, extra_skip_rel=extra_skip)

    # 3. Copy hidden original tests into tests/private_tests/ preserving relative paths
    priv_root = tests_dir / "private_tests"
    for d in orig_dirs:
        copy_filtered(d, priv_root / d.relative_to(tgt_proj))

    # 4. Write standardized build configs & run_tests.sh
    env_files, eval_files, pub_cmd, priv_cmd = make_build_configs(target_lang, tgt_proj, pub_rels, orig_rels)
    for rel, content in env_files.items():
        write_lf(env_tgt / rel, content, executable=(rel == "run_tests.sh"))
    for rel, content in eval_files.items():
        write_lf(tests_dir / "eval_configs" / rel, content)

    # 5. Write task.toml
    is_known = (pair, repo_name) in known_issues
    task_toml = f"""version = "1.0"

[metadata]
project = {json.dumps(repo_name)}
task_name = {json.dumps(repo_name)}
translation_pair = {json.dumps(pair)}
source_language = {json.dumps(src_lang)}
target_language = {json.dumps(target_lang)}
base_image = {json.dumps(spec.base_image)}
has_public_tests = {"true" if has_pub_code else "false"}
known_dataset_issue = {"true" if is_known else "false"}

[agent]
timeout_sec = {spec.agent_timeout}

[verifier]
timeout_sec = {spec.verifier_timeout}

[environment]
cpus = 2
memory_mb = 4096
storage_mb = 10240
"""
    write_lf(task_dir / "task.toml", task_toml)

    # 6. Write instruction.md
    pub_hint = ", ".join(f"`{r}`" for r in pub_rels) if pub_rels else "`public_tests`"
    instruction = render_instruction(src_lang, target_lang, spec.config_file, pub_hint)
    write_lf(task_dir / "instruction.md", instruction)

    # 7. Write environment/Dockerfile
    dockerfile = f"""FROM {spec.base_image}

WORKDIR /workspace

COPY source_project/ /workspace/source_project/
RUN chmod -R a-w /workspace/source_project

COPY target_project/ /workspace/target_project/
WORKDIR /workspace/target_project
RUN sed -i 's/\\r$//' run_tests.sh && chmod +x run_tests.sh \\
    && git init \\
    && git config user.email "eval@harbor.local" \\
    && git config user.name "Harbor" \\
    && git add -A \\
    && git commit -m "Initial empty translation state"
"""
    write_lf(env_dir / "Dockerfile", dockerfile)

    # 8. Write tests/test.sh
    restore_items = list(spec.restore_paths)
    test_sh = render_test_sh(repo_name, target_lang, restore_items, pub_rels, pub_cmd, priv_cmd)
    write_lf(tests_dir / "test.sh", test_sh, executable=True)

    return task_dir


def render_instruction(src_lang: str, target_lang: str, config_file: str, pub_hint: str) -> str:
    """Render Harbor instruction.md referencing real build config and public tests."""
    return f"""Your task is to translate the {src_lang} repository in `/workspace/source_project` into {target_lang} inside `/workspace/target_project`.

## Workspace Layout
- `/workspace/source_project`: Read-only reference {src_lang} repository.
- `/workspace/target_project`: Target {target_lang} workspace containing build configuration (`{config_file}`), `run_tests.sh`, and public tests under {pub_hint}.

## Instructions
1. Inspect `/workspace/source_project`, `/workspace/target_project/{config_file}`, and the public tests under {pub_hint} to understand the required target module layout, package/namespace conventions, dependencies, and API behavior.
2. Implement the {target_lang} source code in `/workspace/target_project` without creating or modifying build, packaging, script, or test files.
3. Run `bash ./run_tests.sh` inside `/workspace/target_project` to verify your implementation against the public tests.
4. Do not modify or delete `run_tests.sh`, build configuration files, or files under {pub_hint}; they will be restored before final grading against the held-out private test suite.
"""


def write_manifests(out_root: Path, built: list[tuple[str, str, Path]]) -> None:
    tasks_list = [
        {"name": f"{pair}__{repo}", "path": f"{pair}/{repo}"}
        for pair, repo, _ in built
    ]
    registry = [{
        "name": "repo-trans-harbor",
        "version": "1.0",
        "description": f"Repository-level from-scratch code translation benchmark ({len(built)} tasks)",
        "tasks": tasks_list,
    }]
    write_lf(out_root / "registry.json", json.dumps(registry, indent=2, ensure_ascii=False) + "\n")

    pairs = sorted({pair for pair, _, _ in built})
    datasets_yaml = "\n".join(f"  - path: {out_root / p}" for p in pairs)
    job_yaml = f"""jobs_dir: /home/srp/SRP/localization_planning/harbor/harbor_jobs
n_attempts: 1
n_concurrent_trials: 2
environment:
  type: docker
  force_build: false
  delete: true
datasets:
{datasets_yaml}
"""
    write_lf(out_root / "job.yaml", job_yaml)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset-root", type=Path, default=DEFAULT_DATASET_ROOT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--issues-md", type=Path, default=DEFAULT_ISSUES_MD)
    parser.add_argument("--only", action="append", default=[], help="Filter pair/repo, repeatable")
    args = parser.parse_args()

    known_issues = load_known_issues(args.issues_md)
    only_set = set(args.only)

    built: list[tuple[str, str, Path]] = []
    for pair_dir in sorted(p for p in args.dataset_root.iterdir() if p.is_dir() and "_to_" in p.name):
        for repo_dir in sorted(r for r in pair_dir.iterdir() if r.is_dir()):
            key = f"{pair_dir.name}/{repo_dir.name}"
            if only_set and key not in only_set:
                continue
            task_dir = build_one(pair_dir.name, repo_dir.name, repo_dir, args.out, known_issues)
            built.append((pair_dir.name, repo_dir.name, task_dir))
            print(f"Built {key} -> {task_dir}")

    write_manifests(args.out, built)
    print(f"Done: {len(built)} tasks built in {args.out}")


if __name__ == "__main__":
    main()
