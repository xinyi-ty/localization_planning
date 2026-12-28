"""Shared configuration loading, language routing, and dataset path resolution."""

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

import yaml

ALIASES = {"python": "Python", "java": "Java", "c#": "C#", "csharp": "C#", "c++": "C++", "cpp": "C++", "rust": "Rust"}
SDK_LANGUAGES = {"Python": "python", "Java": "java", "C#": "csharp", "C++": "cpp", "Rust": "rust"}
ABLATION_KEYS = ("disable_batching", "disable_localization", "disable_source_test_bridge")
PAIRS = {
    "C#_to_Java",
    "C++_to_Python",
    "Java_to_C#",
    "Java_to_Python",
    "Python_to_C++",
    "Python_to_Java",
    "Python_to_Rust",
}
# Shared exclusion list for test discovery and resource copying.
SKIP = {
    ".git",
    ".codegraph",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "target",
    "bin",
    "obj",
}


def load_config(path: str | Path | None = None) -> dict:
    """Load default.yaml from the project root unless an explicit path is provided."""
    config_path = Path(__file__).resolve().parents[1] / "default.yaml" if path is None else Path(path)
    return yaml.safe_load(config_path.read_text(encoding="utf-8-sig"))


def language(value: str) -> str:
    if not isinstance(value, str) or value.lower() not in ALIASES:
        raise ValueError("Unknown language: " + str(value))
    return ALIASES[value.lower()]


def ablation_settings(config: dict) -> dict[str, bool]:
    """Parse and validate optional boolean ablation switches."""
    raw = config.get("ablation")
    if raw is None:
        return dict.fromkeys(ABLATION_KEYS, False)
    if not isinstance(raw, dict):
        raise ValueError("ablation config section must be a mapping")
    unknown = sorted(set(raw) - set(ABLATION_KEYS))
    if unknown:
        raise ValueError(f"Unknown ablation switch(es): {', '.join(unknown)}")
    settings: dict[str, bool] = {}
    for key in ABLATION_KEYS:
        value = raw.get(key, False)
        if type(value) is not bool:
            raise ValueError(f"ablation.{key} must be a boolean (true or false)")
        settings[key] = value
    if settings["disable_localization"] and settings["disable_source_test_bridge"]:
        raise ValueError("ablation.disable_localization and ablation.disable_source_test_bridge cannot both be true")
    return settings


def pair_name(value: str) -> str:
    if not isinstance(value, str) or value.lower().count("_to_") != 1:
        raise ValueError("Translation pair must use the form Source_to_Target (e.g., Java_to_Python)")
    source, target = value.lower().split("_to_")
    pair = language(source) + "_to_" + language(target)
    if pair not in PAIRS:
        raise ValueError("Unsupported translation pair: " + pair)
    return pair


def repository(root: Path, pair: str, name: str) -> Path:
    if not isinstance(name, str) or not name.strip() or name in {".", ".."} or any(c in name for c in "/\\:\0"):
        raise ValueError("Repository name must be a single directory name")
    base = (root / pair).resolve()
    result = (base / name).resolve()
    if result.parent != base or not result.is_relative_to(root) or not result.is_dir():
        raise ValueError("Repository does not exist or escapes dataset root: " + str(result))
    return result


@dataclass(frozen=True)
class HarborTask:
    root: Path
    pair: str
    repository: str
    source_language: str
    target_language: str
    base_image: str
    has_public_tests: bool
    source_dir: Path
    target_dir: Path


def list_harbor_repositories(root: Path, pair: str) -> list[str]:
    """Return sorted usable Harbor task names (with public tests and no known dataset issue)."""
    base = (Path(root).expanduser().resolve() / pair_name(pair)).resolve()
    if not base.is_dir():
        raise ValueError(f"Translation-pair directory does not exist: {base}")
    names: list[str] = []
    for p in sorted(base.iterdir()):
        toml_path = p / "task.toml"
        if not p.is_dir() or not toml_path.is_file():
            continue
        meta = tomllib.loads(toml_path.read_text(encoding="utf-8")).get("metadata") or {}
        if meta.get("known_dataset_issue") is True or meta.get("has_public_tests") is not True:
            continue
        names.append(p.name)
    return names


def load_harbor_task(root: Path, pair: str, name: str) -> HarborTask:
    """Validate Harbor task metadata and return isolated source_project / target_project paths."""
    expected_pair = pair_name(pair)
    repo = repository(root, expected_pair, name)
    toml_path = repo / "task.toml"
    if not toml_path.is_file():
        raise ValueError(f"Harbor task is missing task.toml: {repo}")
    data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    meta = data.get("metadata")
    if not isinstance(meta, dict):
        raise ValueError(f"Harbor task.toml is missing metadata section: {toml_path}")
    source_lang = language(meta.get("source_language"))
    target_lang = language(meta.get("target_language"))
    meta_pair = pair_name(meta.get("translation_pair"))
    if meta_pair != f"{source_lang}_to_{target_lang}" or meta_pair != expected_pair:
        raise ValueError(
            f"Harbor task language pair mismatch: {toml_path} declares {meta_pair} "
            f"({source_lang}->{target_lang}), expected {expected_pair}"
        )
    base_image = meta.get("base_image")
    if not isinstance(base_image, str) or not base_image.strip():
        raise ValueError(f"Harbor task.toml is missing a valid base_image: {toml_path}")
    has_public_tests = meta.get("has_public_tests")
    if has_public_tests is not True:
        raise ValueError(
            f"Harbor task has no public tests (has_public_tests={has_public_tests}): {expected_pair}/{name}"
        )
    env_dir = (repo / "environment").resolve()
    try:
        source_dir = (env_dir / "source_project").resolve(strict=True)
        target_dir = (env_dir / "target_project").resolve(strict=True)
    except FileNotFoundError as exc:
        raise ValueError(
            f"Harbor task is missing environment/source_project or environment/target_project: {repo}"
        ) from exc
    if any(not p.is_dir() or not p.is_relative_to(repo) for p in (source_dir, target_dir)):
        raise ValueError(f"Harbor project directory does not exist or escapes task root: {repo}")
    return HarborTask(
        root=repo,
        pair=expected_pair,
        repository=name,
        source_language=source_lang,
        target_language=target_lang,
        base_image=base_image.strip(),
        has_public_tests=True,
        source_dir=source_dir,
        target_dir=target_dir,
    )


def public_directories(target: str | Path) -> list[Path]:
    """Locate public_test / public_tests directories without descending into other test folders."""
    roots = []
    for current, dirs, _ in os.walk(target, followlinks=False):
        here = Path(current)
        dirs[:] = sorted(d for d in dirs if d not in SKIP and not (here / d).is_symlink())
        if here.name in {"public_test", "public_tests"}:
            roots.append(here)
            dirs[:] = []
    if not roots:
        raise ValueError("No public_test or public_tests directory found under: " + str(target))
    return roots


def files_under(root: Path) -> list[Path]:
    paths = []
    for current, dirs, names in os.walk(root, followlinks=False):
        here = Path(current)
        dirs[:] = sorted(d for d in dirs if d not in SKIP and not (here / d).is_symlink())
        for name in sorted(names):
            path = here / name
            if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                raise ValueError("Unsupported symlink in input files: " + str(path))
            if path.suffix in {".pyc", ".pyo", ".log"}:
                continue
            paths.append(path)
    return paths
