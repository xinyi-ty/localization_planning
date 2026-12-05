"""从编译或收集日志中抽取可供模型修正的诊断。"""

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

# Rust 错误段内的位置行与源码行，跟着所属 error 一起保留。
RUST_CONTEXT = re.compile(r"^\s*(?:-->|\||=|\d+\s*\|)")


def _normalize(line: str) -> str:
    """去掉行号与数字，让同一错误的不同实例折叠成一条。"""
    return re.sub(r"\d+", "N", line.strip())


def extract_diagnostics(language: str, log: Path) -> list[str]:
    """抽取去重后的诊断行，供修正请求使用；无诊断时返回空列表。"""
    patterns = DIAGNOSTIC_PATTERNS.get(language)
    if not patterns:
        raise ValueError(f"不支持的诊断语言：{language}")
    if not log.is_file():
        raise ValueError(f"编译日志缺失：{log}")

    text = log.read_text(encoding="utf-8", errors="replace")
    collected: list[str] = []
    seen: set[str] = set()
    # Rust 的位置行与源码行只在 error 段内有意义，warning 段的同类行是噪声。
    in_rust_error = False
    for line in text.splitlines():
        stripped = line.rstrip()
        if not stripped.strip() or NOISE.search(stripped):
            continue
        if language == "Rust":
            if re.match(r"^(?:error|warning)(?:\[E\d+\])?:", stripped):
                in_rust_error = stripped.startswith("error")
            elif not in_rust_error or not RUST_CONTEXT.search(stripped):
                continue
            if not in_rust_error and not any(p.search(stripped) for p in patterns):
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


# 运行期契约错误：编译期查不出，但异常类型足以说明产物与公测约定不一致。
CONTRACT_ERRORS = (
    "AttributeError", "TypeError", "ImportError", "ModuleNotFoundError", "NameError",
)

# 断言失败属于实现语义问题，回喂容易诱导模型硬编码期望值，不走修正回路。
SEMANTIC_ERRORS = ("AssertionError",)


def contract_failure(language: str, log: Path) -> list[str]:
    """判断测试执行失败是否属于契约错误，是则返回诊断行。"""
    if language != "Python" or not log.is_file():
        return []
    text = log.read_text(encoding="utf-8", errors="replace")
    if not any(name in text for name in CONTRACT_ERRORS):
        return []
    if any(re.search(rf"^E\s+{name}:", text, re.M) for name in SEMANTIC_ERRORS):
        return []
    return extract_diagnostics(language, log)
