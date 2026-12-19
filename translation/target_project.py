"""准备目标候选工程，并发布通过累计公测的结果。"""

from dataclasses import dataclass, field
from pathlib import Path
import shutil

from localization.codegraph import SymbolIdentity, symbol_identity

from .file_tools import SOURCE_LAYOUTS, _READONLY_DIRS


@dataclass
class PublishedTranslation:
    """当前正式工程已交付的业务文件与入口。"""

    files: set[str] = field(default_factory=set)
    implemented: set[SymbolIdentity] = field(default_factory=set)

    def record(self, result: dict) -> None:
        """更新已经通过公测并发布的本批交付。"""
        self.files.update(result["generated_files"])
        self.implemented.update(symbol_identity(key) for key in result["implemented"])


def prepare_candidate(
    assembled: Path,
    assembled_tests: list[str],
    candidate: Path,
    project: Path,
    business_files: set[str],
) -> list[Path]:
    """复制累计公测与资源，并加入前批已交付的业务文件。"""
    if not assembled_tests:
        raise ValueError("组装未提供本批公测文件")
    for filename in assembled_tests:
        path = Path(filename).resolve(strict=True)
        if not path.is_file() or not path.is_relative_to(assembled):
            raise ValueError(f"公测文件路径无效：{filename}")
    shutil.copytree(assembled, candidate)
    test_paths = sorted(path for path in candidate.rglob("*") if path.is_file())
    for filename in sorted(business_files):
        destination = candidate / filename
        if destination.exists():
            raise ValueError(f"业务文件与本批公测或资源冲突：{filename}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(project / filename, destination)
    return test_paths


def publish_project(candidate: Path, project: Path, previous: Path) -> None:
    """发布通过公测的候选目录，移动失败时恢复上一次正式目录。"""
    if project.exists():
        project.rename(previous)
    try:
        candidate.rename(project)
    except OSError as exc:
        if previous.exists():
            try:
                previous.rename(project)
            except OSError as restore_error:
                exc.add_note(f"正式目录恢复失败，上一批仍保留在 {previous}：{restore_error}")
        raise


def seed_initial_business_files(original_tests: Path, target: Path, language: str) -> set[str]:
    """将 Harbor 任务自带的初始业务脚手架（如 Rust src/*.rs）拷入正式工程并返回其相对路径集合。"""
    layout = SOURCE_LAYOUTS[language]
    skip_dirs = _READONLY_DIRS | {".git", ".codegraph"}
    seeded: set[str] = set()
    for root_name, suffixes in layout.items():
        base = original_tests if root_name == "." else original_tests / root_name
        if not base.is_dir():
            continue
        for src in sorted(base.rglob("*")):
            if not src.is_file() or src.suffix not in suffixes:
                continue
            rel = src.relative_to(original_tests)
            if any(part in skip_dirs or part.startswith(".") for part in rel.parts):
                continue
            dst = target / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            seeded.add(rel.as_posix())
    return seeded
