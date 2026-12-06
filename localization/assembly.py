"""公测组装同构复核、模型反馈循环与沙箱物化发布。"""
from collections import Counter
from collections.abc import Iterator
import logging
import os
from pathlib import Path
import shutil
import tempfile

from . import llm
from .assembly_constraints import file_declarations, prepare_round
from .assembly_render import _python_references, _required_import_lines, render_ranges
from .codegraph import CodeGraph, GraphError, request_scope
from .file_context import SourceText, check_snapshot, prompt_files, snapshot_roots
from .prompts import RANGE_ASSEMBLY_PROMPT, build_messages
from .public_test_analysis import analyze_tests, binding_name, import_bindings, test_label, unit_identity
from .public_test_plan import finalize_batches


logger = logging.getLogger(__name__)


def source_items(text, language):
    """导入按原绑定核验，其他非空行按原文顺序核验。"""
    items = []
    for line in text.splitlines(keepends=True):
        parts = import_bindings(line) if language == 'Python' else None
        if parts:
            indent, prefix, bindings, _ = parts
            items.extend(('import', indent, prefix, binding) for binding in bindings)
        elif line.strip() and line.strip() != 'pass':
            items.append(('source', line.rstrip()))
    return items

def _future_bindings(file_imports: list[dict] | tuple[dict, ...]) -> list[tuple]:
    return [
        (entry['source'].strip(), tuple((b['importedName'], b['localName']) for b in entry['bindings']))
        for entry in file_imports
        if entry['moduleSpecifier'] == '__future__'
    ]


def _validate_files(
    files: dict[str, str], constraints: dict, analysis: dict, graph: CodeGraph,
) -> None:
    """通过隔离的上游索引检查用例，按原文核对已识别的定义。"""
    originals = {name: row for name, row in analysis['files'].items() if 'source' in row}
    if not isinstance(files, dict) or not files or not files.keys() <= originals.keys():
        raise ValueError('组装文件为空或包含未知路径')
    if any(not isinstance(text, str) for text in files.values()):
        raise ValueError('组装文件须为完整源码字符串')
    # 校验始终使用新目录，避免同步覆盖原公测索引或使用上一轮节点缓存。
    with tempfile.TemporaryDirectory(prefix='localization-check-') as temporary:
        target = Path(temporary) / 'target_project'
        roots = [target / name for name in constraints['target_layout']]
        for root in roots:
            root.mkdir(parents=True, exist_ok=True)
        for name, text in files.items():
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            raw = text.encode(originals[name]['encoding'])
            if constraints['language'] == 'Python':
                compile(raw, name, 'exec', dont_inherit=True)
            path.write_bytes(raw)
        observed = analyze_tests(roots, constraints['language'], graph)
    # 生成文件的行号会变化，以所属类型、名称和原文关联原始用例，保留出现次数。
    def case_signature(result, row):
        unit = next(unit for unit in result['units'] if unit_identity(unit) == unit_identity(row['unit']))
        return row['case']['filePath'], row['container'], test_label(row), unit['source'].strip()
    expected = Counter(case_signature(analysis, row) for row in analysis['cases'] if row['case'] in constraints['cases'])
    actual = Counter(case_signature(observed, row) for row in observed['cases'])
    if actual != expected:
        missing = [f'{file} {owner}.{name}' for file, owner, name, _ in (expected - actual).elements()]
        extra = [f'{file} {owner}.{name}' for file, owner, name, _ in (actual - expected).elements()]
        raise ValueError(f'上游复核发现未来用例、遗漏或重复用例：缺失或原文不符 {missing}，额外 {extra}')
    # 按原始定义核对正文，保留辅助代码与当前轮测试的实际实现。
    required = {unit_identity(ref) for ref in constraints['required_units']}
    present = Counter((unit['filePath'], unit['source'].strip()) for unit in observed['units'])
    required_counts = Counter((unit['filePath'], unit['source'].strip()) for unit in analysis['units']
                              if unit_identity(unit) in required)
    if required_counts - present:
        raise ValueError('组装改变或遗漏上游已识别的测试或辅助定义')
    for declaration in constraints.get('required_declarations', ()):
        name = declaration['filePath']
        original_lines = originals[name]['source'].splitlines(keepends=True)
        text = ''.join(original_lines[declaration['startLine'] - 1:declaration['endLine']])
        if text not in files.get(name, ''):
            raise ValueError(
                f"组装遗漏或改动了公测实例化或引用的类型声明：{name} {declaration['qualifiedName']}"
                f"（原文第 {declaration['startLine']}–{declaration['endLine']} 行）")
    original_helpers = Counter((unit['filePath'], unit['source'].strip()) for unit in analysis['units']
                               if unit['kind'] != 'test')
    actual_helpers = Counter((unit['filePath'], unit['source'].strip()) for unit in observed['units']
                             if unit['kind'] != 'test')
    if actual_helpers - original_helpers:
        raise ValueError('组装改变了辅助定义的原始实现')
    for name, text in files.items():
        original = originals[name]['source']
        allowed = iter(source_items(original, constraints['language']))
        for item in source_items(text, constraints['language']):
            if not any(candidate == item for candidate in allowed):
                raise ValueError('组装新增或重排了原文件之外的代码或导入绑定：' + name)
        original_imports = analysis.get('imports', {}).get(name, ())
        if constraints['language'] in {'Rust', 'Java', 'C#', 'C++'}:
            original_lines = original.splitlines()
            candidate_lines = set(text.splitlines())
            imports = _required_import_lines(original_imports, original, text, constraints['language'])
            missing = [f'{i}: {original_lines[i - 1].strip()}'
                       for i in sorted(imports) if original_lines[i - 1] not in candidate_lines]
            if missing:
                raise ValueError(f"组装删除了保留代码仍引用的导入：{name} {', '.join(missing)}")
        if constraints['language'] == 'Python':
            retained = _python_references(text, name)
            before = Counter(item for item in source_items(original, 'Python') if item[0] == 'import')
            after = Counter(item for item in source_items(text, 'Python') if item[0] == 'import')
            missing = sorted(binding_name(item[-1]) for item in before - after if binding_name(item[-1]) in retained)
            if missing:
                raise ValueError(f'组装删除了保留代码仍引用的导入：{name} {missing}')
            observed_imports = observed.get('imports', {}).get(name, ())
            if _future_bindings(original_imports) != _future_bindings(observed_imports):
                raise ValueError('组装删除或改变了原有编译指令：' + name)


def _assemble_round(stage: dict, analysis: dict, graph: CodeGraph, number: int) -> dict[str, str]:
    """向模型请求源码范围，校验未通过时按统一反馈机制重试。"""
    constraints = stage['constraints']
    payload = {**stage['context'], 'constraints': constraints}

    def validate_round(response: dict) -> dict[str, str]:
        selection = llm.json_response(response)
        try:
            files = render_ranges(selection, analysis, constraints['fixed_lines'],
                                  declarations=stage.get('file_declarations'),
                                  blocked_lines=stage.get('blocked_lines'))
            logger.info('LLM组装完成，用量：%s', response.get('usage'))
            _validate_files(files, constraints, analysis, graph)
        except (ValueError, SyntaxError) as exc:
            if isinstance(exc, llm.FeedbackError) or str(exc).startswith('SOURCE_CHANGED'):
                raise
            feedback = llm.FeedbackError(str(exc))
            for note in getattr(exc, '__notes__', ()):
                feedback.add_note(note)
            raise feedback from exc
        return files

    def rebuild_with_error(
        _messages: list[dict[str, str]], _response: dict, exc: llm.FeedbackError, _attempt: int,
    ) -> list[dict[str, str]]:
        updated = {**payload, 'validation_error': '\n'.join([str(exc), *getattr(exc, '__notes__', ())])}
        return build_messages(RANGE_ASSEMBLY_PROMPT, updated)

    files, _ = llm.request_with_feedback(
        build_messages(RANGE_ASSEMBLY_PROMPT, payload),
        validate_round,
        f'第{number}轮原文范围组装',
        max_retries=2,
        build_feedback=rebuild_with_error,
    )
    return files


def _write_round(
    candidate_files: dict[str, str], constraints: dict, analysis: dict, round_dir: Path,
) -> list[str]:
    """写入已通过校验的文件及原始公测资源。"""
    target = Path(round_dir)
    target.mkdir(parents=True, exist_ok=True)
    for name, text in candidate_files.items():
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode(analysis['files'][name]['encoding']))
    root = Path(analysis['snapshot']['root'])
    for name, row in analysis['files'].items():
        if row.get('resource'):
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / name, path)
    names = sorted({ref['filePath'] for ref in constraints['cases']})
    return [str(target / name) for name in names]


def _assembly_output(output: Path, analysis: dict) -> Path:
    """统一校验独立组装与逐批组装的输出目录。"""
    if not output.is_absolute():
        raise ValueError('输出目录须为绝对路径')
    if output.is_symlink():
        raise FileExistsError('不覆盖已有输出目录：' + str(output))
    output = output.resolve()
    roots = snapshot_roots(analysis['snapshot'])
    if any(output.is_relative_to(p) or p.is_relative_to(output) for p in roots):
        raise ValueError('输出目录不能覆盖或位于原测试目录内')
    if output.exists():
        raise FileExistsError('不覆盖已有输出目录：' + str(output))
    output.parent.mkdir(parents=True, exist_ok=True)
    return output


@request_scope
def _write_checked_round(
    batches: dict[int, list[dict]], index: int, previous: dict[str, str],
    analysis: dict, graph: CodeGraph, target: Path,
) -> list[str]:
    """单轮查询、组装、校验和写入。"""
    stage = prepare_round(batches, index, previous, analysis, graph)
    candidate = _assemble_round(stage, analysis, graph, index)
    return _write_round(candidate, stage['constraints'], analysis, target)


def iter_assembled_tests(
    batches: dict[int | str, list[dict]], analysis: dict, graph: CodeGraph,
    *, output_dir: Path,
) -> Iterator[tuple[int, list[str]]]:
    """只在调用方请求下一轮时生成下一套累计公测。"""
    check_snapshot(analysis['snapshot'])
    batches = finalize_batches(batches, analysis, require_all=True)
    output = _assembly_output(output_dir, analysis)
    output.mkdir()
    previous: dict[str, str] = {}
    for index in batches:
        round_dir = output / f'round_{index:03d}'
        try:
            with tempfile.TemporaryDirectory(prefix='.assemble-', dir=output) as temporary:
                staging = Path(temporary) / 'round'
                target = staging / 'target_project'
                paths = _write_checked_round(batches, index, previous, analysis, graph, target)
                previous = {
                    path.relative_to(target).as_posix():
                        SourceText(path.read_bytes(), analysis['language'] == 'Python').text
                    for path in target.rglob('*') if path.is_file()
                    and 'source' in analysis['files'].get(path.relative_to(target).as_posix(), {})
                }
                staging.rename(round_dir)
        except (ValueError, SyntaxError, GraphError, OSError) as exc:
            logger.error('第%s轮组装失败：%s', index, exc)
            exc.add_note(f'第 {index} 轮累计公测组装失败')
            raise
        yield index, [str(round_dir / Path(path).relative_to(staging)) for path in paths]


def assemble_tests(
    batches: dict[int | str, list[dict]], analysis: dict, graph: CodeGraph,
    *, output_dir: str | Path | None = None,
) -> dict[int, list[str]]:
    """独立组装接口在全部轮次验收后统一发布。"""
    output = (
        Path(output_dir) if output_dir is not None
        else Path(tempfile.gettempdir()) / ('localization-rounds-' + os.urandom(8).hex())
    )
    output = _assembly_output(output, analysis)
    with tempfile.TemporaryDirectory(prefix='.assemble-', dir=output.parent) as temporary:
        staging = Path(temporary) / 'result'
        rounds = dict(iter_assembled_tests(batches, analysis, graph, output_dir=staging))
        staging.rename(output)
    return {
        number: [str(output / Path(path).relative_to(staging)) for path in paths]
        for number, paths in rounds.items()
    }
