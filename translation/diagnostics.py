"""从编译、收集或运行期测试日志中抽取可供模型修正的诊断。"""

from pathlib import Path
import re


# 各语言编译器的错误行形态，保留文件路径、行号与错误码。
DIAGNOSTIC_PATTERNS = {
    "Python": (
        re.compile(r"^E\s+\S.*$"),
        re.compile(r"^(?:ImportError|ModuleNotFoundError|AttributeError|TypeError|NameError|SyntaxError)\b.*$"),
        re.compile(r"^\s*File \"[^\"]+\", line \d+.*$"),
    ),
    "Java": (
        re.compile(r"^\[ERROR\].*$"),
    ),
    "C#": (
        re.compile(r"^.*\berror CS\d+:.*$"),
    ),
    "C++": (
        re.compile(r"^.*:\d+:\d+:\s+(?:fatal )?error:.*$"),
        re.compile(r"^.*\b(?:error|note):.*$"),
    ),
    "Rust": (
        re.compile(r"^error(?:\[E\d+\])?:.*$"),
    ),
}

# 运行期测试失败摘要模式，覆盖五种目标语言的异常与断言差异。
TEST_FAILURE_PATTERNS = {
    "Python": (
        re.compile(r"^FAILED\s+.*$"),
        re.compile(r"^E\s+\S.*$"),
        re.compile(r"^\s*File \"[^\"]+\", line \d+.*$"),
    ),
    "Java": (
        re.compile(r"^\[ERROR\].*$"),
        re.compile(r"<<<\s*(?:FAILURE|ERROR)!"),
        re.compile(r"(?:AssertionFailedError|AssertionError|expected:|but was:|Exception:)"),
    ),
    "C#": (
        re.compile(r"^\s*Failed\s+.*$"),
        re.compile(r"(?:Assert\.|Expected:|Actual:|Exception:|error CS\d+:)"),
    ),
    "C++": (
        re.compile(r"\[\s*FAILED\s*\]"),
        re.compile(r"(?:Expected equality|Expected:|Actual:|SEGFAULT|Segmentation fault|unknown file:\s*Failure)"),
    ),
    "Rust": (
        re.compile(r"^test\s+\S+.*\.\.\.\s+FAILED\s*$"),
        re.compile(r"(?:panicked at|assertion|^\s*(?:left|right):)"),
    ),
}

# 构建工具自身的失败汇总行不含契约信息，抽取时丢弃。
NOISE = re.compile(
    r"命令失败|退出码|BUILD FAILURE|ERROR\] Failed to execute goal|"
    r"ERROR\] To see the full stack trace|ERROR\] Re-run Maven|"
    r"ERROR\] For more information|ERROR\] -> \[Help|ERROR\] \[Help \d+\]|"
    r"could not compile|gmake(?:\[\d+\])?: \*\*\*|make(?:\[\d+\])?: \*\*\*|"
    r"^\[ERROR\]\s*$|^\[INFO\]|^\[WARNING\]|"
    r"^\[ERROR\] COMPILATION ERROR\s*:?\s*$",
)

# 诊断需要保留上下文行（Rust 的 --> 与 | 行），但不重复同一位置。
MAX_DIAGNOSTICS = 40
MAX_DIAGNOSTIC_CHARS = 400
TAIL_FALLBACK_LINES = 20

# Rust 错误段内的位置行与源码行，跟着所属 error 一起保留。
RUST_CONTEXT = re.compile(r"^\s*(?:-->|\||=|\d+\s*\|)")


def _normalize(line: str) -> str:
    """去掉行号与数字，让同一错误的不同实例折叠成一条。"""
    return re.sub(r"\d+", "N", line.strip())


def _collect_matching_lines(
    language: str, text: str, patterns: tuple[re.Pattern[str], ...], *, rust_blocks: bool,
) -> list[str]:
    """按给定正则抽取去重诊断行。"""
    collected: list[str] = []
    seen: set[str] = set()
    in_rust_error = False
    for line in text.splitlines():
        stripped = line.rstrip()
        if not stripped.strip() or NOISE.search(stripped):
            continue
        if rust_blocks and language == "Rust":
            if re.match(r"^(?:error|warning)(?:\[E\d+\])?:", stripped):
                in_rust_error = stripped.startswith("error")
                if not in_rust_error:
                    continue
            elif not in_rust_error or not RUST_CONTEXT.search(stripped):
                continue
        elif not any(pattern.search(stripped) for pattern in patterns):
            continue
        entry = stripped[:MAX_DIAGNOSTIC_CHARS]
        key = _normalize(entry)
        if key in seen:
            continue
        seen.add(key)
        collected.append(entry)
        if len(collected) >= MAX_DIAGNOSTICS:
            break
    return collected


def extract_diagnostics(language: str, log: Path) -> list[str]:
    """抽取去重后的诊断行，供修正请求使用；无诊断时返回空列表。"""
    patterns = DIAGNOSTIC_PATTERNS.get(language)
    if not patterns:
        raise ValueError(f"不支持的诊断语言：{language}")
    if not log.is_file():
        raise ValueError(f"编译日志缺失：{log}")

    text = log.read_text(encoding="utf-8", errors="replace")
    return _collect_matching_lines(language, text, patterns, rust_blocks=True)


def test_failure_diagnostics(language: str, log: Path) -> list[str]:
    """从五种语言的累计公测失败日志中抽取编译、运行期异常及断言失败诊断。"""
    if language not in DIAGNOSTIC_PATTERNS or not log.is_file():
        return []
    text = log.read_text(encoding="utf-8", errors="replace")
    collected = extract_diagnostics(language, log)
    seen = {_normalize(entry) for entry in collected}
    extra_patterns = TEST_FAILURE_PATTERNS.get(language, ())
    for entry in _collect_matching_lines(language, text, extra_patterns, rust_blocks=False):
        key = _normalize(entry)
        if key in seen:
            continue
        seen.add(key)
        collected.append(entry)
        if len(collected) >= MAX_DIAGNOSTICS:
            break
    if collected:
        return collected
    tail = [
        line.rstrip()[:MAX_DIAGNOSTIC_CHARS]
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("$ ") and not NOISE.search(line)
    ]
    return tail[-TAIL_FALLBACK_LINES:]


def contract_failure(language: str, log: Path) -> list[str]:
    """兼容旧入口：从失败公测日志抽取可供修正的运行期诊断。"""
    return test_failure_diagnostics(language, log)
