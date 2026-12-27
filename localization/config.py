"""共享配置读取、语言路由与数据集位置。"""
from dataclasses import dataclass
import os
from pathlib import Path
import tomllib

import yaml

ALIASES = {"python": "Python", "java": "Java", "c#": "C#", "csharp": "C#",
           "c++": "C++", "cpp": "C++", "rust": "Rust"}
SDK_LANGUAGES = {"Python": "python", "Java": "java", "C#": "csharp", "C++": "cpp", "Rust": "rust"}
PAIRS = {"C#_to_Java", "C++_to_Python", "Java_to_C#", "Java_to_Python",
         "Python_to_C++", "Python_to_Java", "Python_to_Rust"}
# 公测发现和资源复制采用同一排除范围，避免把索引、环境和构建产物带入批次。
SKIP = {".git", ".codegraph", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", "target", "bin", "obj"}


def load_config(path: str | Path | None = None) -> dict:
    """默认读取项目根目录的配置，调用方也可显式指定文件路径。"""
    config_path = Path(__file__).resolve().parents[1] / "default.yaml" if path is None else Path(path)
    return yaml.safe_load(config_path.read_text(encoding="utf-8-sig"))


def language(value: str) -> str:
    if not isinstance(value, str) or value.lower() not in ALIASES:
        raise ValueError("未知语言：" + str(value))
    return ALIASES[value.lower()]


def pair_name(value: str) -> str:
    if not isinstance(value, str) or value.lower().count("_to_") != 1:
        raise ValueError("翻译对格式应为Java_to_Python等")
    source, target = value.lower().split("_to_")
    pair = language(source) + "_to_" + language(target)
    if pair not in PAIRS:
        raise ValueError("不支持的翻译对：" + pair)
    return pair



def repository(root: Path, pair: str, name: str) -> Path:
    if not isinstance(name, str) or not name.strip() or name in {".", ".."} or any(c in name for c in "/\\:\0"):
        raise ValueError("仓库名必须是单个目录名")
    base = (root / pair).resolve()
    result = (base / name).resolve()
    if result.parent != base or not result.is_relative_to(root) or not result.is_dir():
        raise ValueError("仓库不存在或路径越界：" + str(result))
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
    """按目录名排序返回指定翻译对下可用（有公测且无已知数据问题）的 Harbor 任务名。"""
    base = (Path(root).expanduser().resolve() / pair_name(pair)).resolve()
    if not base.is_dir():
        raise ValueError(f"翻译对目录不存在：{base}")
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
    """校验 Harbor 任务元数据并返回隔离后的 source_project / target_project 路径。"""
    expected_pair = pair_name(pair)
    repo = repository(root, expected_pair, name)
    toml_path = repo / "task.toml"
    if not toml_path.is_file():
        raise ValueError(f"Harbor 任务缺少 task.toml：{repo}")
    data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    meta = data.get("metadata")
    if not isinstance(meta, dict):
        raise ValueError(f"Harbor task.toml 缺少 metadata 段：{toml_path}")
    source_lang = language(meta.get("source_language"))
    target_lang = language(meta.get("target_language"))
    meta_pair = pair_name(meta.get("translation_pair"))
    if meta_pair != f"{source_lang}_to_{target_lang}" or meta_pair != expected_pair:
        raise ValueError(
            f"Harbor 任务语言对不一致：{toml_path} 声明 {meta_pair}（{source_lang}->{target_lang}），期望 {expected_pair}"
        )
    base_image = meta.get("base_image")
    if not isinstance(base_image, str) or not base_image.strip():
        raise ValueError(f"Harbor task.toml 缺少有效的 base_image：{toml_path}")
    has_public_tests = meta.get("has_public_tests")
    if has_public_tests is not True:
        raise ValueError(
            f"Harbor 任务无公测（has_public_tests={has_public_tests}），无法按公测分批翻译：{expected_pair}/{name}"
        )
    env_dir = (repo / "environment").resolve()
    try:
        source_dir = (env_dir / "source_project").resolve(strict=True)
        target_dir = (env_dir / "target_project").resolve(strict=True)
    except FileNotFoundError as exc:
        raise ValueError(f"Harbor 任务缺少 environment/source_project 或 environment/target_project：{repo}") from exc
    if any(not p.is_dir() or not p.is_relative_to(repo) for p in (source_dir, target_dir)):
        raise ValueError(f"Harbor 工程目录不存在或越界：{repo}")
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
    """保留Java包目录和Rust tests/public_tests，不进入其他测试文件。"""
    roots = []
    for current, dirs, _ in os.walk(target, followlinks=False):
        here = Path(current)
        dirs[:] = sorted(d for d in dirs if d not in SKIP and not (here / d).is_symlink())
        if here.name in {"public_test", "public_tests"}:
            roots.append(here)
            dirs[:] = []
    if not roots:
        raise ValueError("未找到public_test或public_tests目录：" + str(target))
    return roots


def files_under(root: Path) -> list[Path]:
    paths = []
    for current, dirs, names in os.walk(root, followlinks=False):
        here = Path(current)
        dirs[:] = sorted(d for d in dirs if d not in SKIP and not (here / d).is_symlink())
        for name in sorted(names):
            path = here / name
            if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                raise ValueError("输入文件链接不受支持：" + str(path))
            if path.suffix in {".pyc", ".pyo", ".log"}:
                continue
            paths.append(path)
    return paths
