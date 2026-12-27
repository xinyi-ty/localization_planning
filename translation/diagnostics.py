"""Extract deduplicated compiler, collection, and runtime diagnostics with source context."""

import re
from pathlib import Path

# Compiler diagnostic line patterns preserving file paths, line numbers, and error codes.
DIAGNOSTIC_PATTERNS = {
    "Python": (
        re.compile(r"^E\s+\S.*$"),
        re.compile(r"^(?:ImportError|ModuleNotFoundError|AttributeError|TypeError|NameError|SyntaxError)\b.*$"),
        re.compile(r"^\s*File \"[^\"]+\", line \d+.*$"),
        re.compile(r"^[^\s:]+\.py:\d+:\s+\S.*$"),
    ),
    "Java": (
        re.compile(r"^\[ERROR\].*$"),
        re.compile(
            r"^\s+(?:symbol|location|required|found|reason|equality constraints|lower bounds|upper bounds):\s+\S.*$"
        ),
    ),
    "C#": (re.compile(r"^.*\berror CS\d+:.*$"),),
    "C++": (
        re.compile(r"^.*:\d+:\d+:\s+(?:fatal )?error:.*$"),
        re.compile(r"^.*\b(?:error|note):.*$"),
        re.compile(r"^.*\b(?:undefined reference to|multiple definition of)\b.*$"),
    ),
    "Rust": (re.compile(r"^error(?:\[E\d+\])?:.*$"),),
}

# Additional runtime test-failure summary patterns layered onto DIAGNOSTIC_PATTERNS.
TEST_FAILURE_PATTERNS = {
    "Python": (re.compile(r"^FAILED\s+.*$"),),
    "Java": (
        re.compile(r"<<<\s*(?:FAILURE|ERROR)!"),
        re.compile(r"(?:AssertionFailedError|AssertionError|expected:|but was:|Exception:)"),
    ),
    "C#": (
        re.compile(r"^\s*Failed\s+.*$"),
        re.compile(r"(?:Assert\.|Expected:|Actual:|Exception:)"),
        re.compile(r"^\s*at\s+.*\bin\s+\S+\.cs:line\s+\d+\s*$"),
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

# Build-tool wrapper summaries carry no contract information and are dropped.
NOISE = re.compile(
    r"command failed|exit code|BUILD FAILURE|ERROR\] Failed to execute goal|"
    r"ERROR\] To see the full stack trace|ERROR\] Re-run Maven|"
    r"ERROR\] For more information|ERROR\] -> \[Help|ERROR\] \[Help \d+\]|"
    r"could not compile|gmake(?:\[\d+\])?: \*\*\*|make(?:\[\d+\])?: \*\*\*|"
    r"^\[ERROR\]\s*$|^\[INFO\]|^\[WARNING\]|"
    r"^\[ERROR\] COMPILATION ERROR\s*:?\s*$",
)

# Keep context lines (e.g., Rust --> / | lines) while capping total diagnostic volume.
MAX_DIAGNOSTICS = 40
MAX_DIAGNOSTIC_CHARS = 400
TAIL_FALLBACK_LINES = 20
MAX_CONTEXT_SNIPPETS = 10
CONTEXT_RADIUS = 2

# Rust compiler span lines associated with the enclosing error header.
RUST_CONTEXT = re.compile(r"^\s*(?:-->|\||=|\d+\s*\|)")

# Common file:line patterns used to attach source context snippets.
_SRC_EXT = r"(?:java|cs|cpp|cc|cxx|c|h|hpp|hh|hxx|py|rs)"
_LOCATION_PATTERNS = (
    re.compile(rf"(?P<path>(?:/workspace/|/target_project/)?[^\s:()\"']+\.{_SRC_EXT}):\[(?P<line>\d+)(?:,\d+)?\]"),
    re.compile(rf"(?P<path>(?:/workspace/|/target_project/)?[^\s:()\"']+\.{_SRC_EXT})\((?P<line>\d+)(?:,\d+)?\)"),
    re.compile(rf"(?P<path>(?:/workspace/|/target_project/)?[^\s:()\"\']+\.{_SRC_EXT}):line\s+(?P<line>\d+)\b"),
    re.compile(rf"(?P<path>(?:/workspace/|/target_project/)?[^\s:()\"']+\.{_SRC_EXT}):(?P<line>\d+)(?::\d+)?\b"),
    re.compile(r'File "(?P<path>(?:/workspace/|/target_project/)?[^"]+\.py)", line (?P<line>\d+)'),
)


def _normalize(line: str) -> str:
    """Collapse numeric positions so repeated instances of the same error deduplicate."""
    return re.sub(r"\d+", "N", line.strip())


def _collect_matching_lines(
    language: str,
    text: str,
    patterns: tuple[re.Pattern[str], ...],
    *,
    rust_blocks: bool,
    extra_patterns: tuple[re.Pattern[str], ...] = (),
) -> list[str]:
    """Scan log text once and collect deduplicated diagnostic lines."""
    collected: list[str] = []
    seen: set[str] = set()
    in_rust_error = False
    rust_panic_lines = 0
    for line in text.splitlines():
        stripped = line.rstrip()
        if not stripped.strip() or NOISE.search(stripped):
            rust_panic_lines = 0
            continue
        if rust_blocks and language == "Rust":
            if re.match(r"^(?:error|warning)(?:\[E\d+\])?:", stripped):
                rust_panic_lines = 0
                in_rust_error = stripped.startswith("error")
                if not in_rust_error:
                    continue
            elif extra_patterns and "panicked at" in stripped:
                in_rust_error = False
                rust_panic_lines = 5
            elif rust_panic_lines > 0 and not (
                stripped.startswith(("note: run with `RUST_BACKTRACE", "---- ", "test result:"))
                or stripped == "failures:"
            ):
                rust_panic_lines -= 1
            elif not (in_rust_error and RUST_CONTEXT.search(stripped)) and not any(
                pattern.search(stripped) for pattern in extra_patterns
            ):
                rust_panic_lines = 0
                continue
        elif not any(pattern.search(stripped) for pattern in (*patterns, *extra_patterns)):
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


def _resolve_diagnostic_file(raw_path: str, project_root: Path) -> tuple[str, Path] | None:
    """Safely map a container or relative path from diagnostics back to a file in project_root."""
    cleaned = raw_path
    for prefix in ("/workspace/", "/target_project/"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    cleaned = cleaned.removeprefix("./")
    candidate = Path(cleaned)
    resolved = candidate.resolve() if candidate.is_absolute() else (project_root / candidate).resolve()
    if not resolved.is_relative_to(project_root) or not resolved.is_file():
        return None
    return resolved.relative_to(project_root).as_posix(), resolved


def _attach_source_context(language: str, diagnostics: list[str], project: Path | None) -> list[str]:
    """Attach line+-2 source snippets (Rust attaches context only for runtime panicked at lines)."""
    if project is None or not diagnostics:
        return diagnostics
    project_root = project.resolve()
    output: list[str] = []
    seen_locs: set[tuple[str, int]] = set()
    file_cache: dict[Path, list[str]] = {}
    attached = 0
    for entry in diagnostics:
        output.append(entry)
        if attached >= MAX_CONTEXT_SNIPPETS:
            continue
        if language == "Rust" and "panicked at" not in entry:
            continue
        match = next((m for pat in _LOCATION_PATTERNS if (m := pat.search(entry))), None)
        if not match:
            continue
        resolved_info = _resolve_diagnostic_file(match.group("path"), project_root)
        if resolved_info is None:
            continue
        rel_posix, resolved = resolved_info
        line_no = int(match.group("line"))
        if (rel_posix, line_no) in seen_locs:
            continue
        if resolved not in file_cache:
            file_cache[resolved] = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
        lines = file_cache[resolved]
        if not (1 <= line_no <= len(lines)):
            continue
        seen_locs.add((rel_posix, line_no))
        attached += 1
        start = max(1, line_no - CONTEXT_RADIUS)
        end = min(len(lines), line_no + CONTEXT_RADIUS)
        output.append(f"  Context ({rel_posix}:{start}-{end}):")
        for idx in range(start, end + 1):
            marker = ">" if idx == line_no else " "
            output.append(f"  {marker} {idx:4d} | {lines[idx - 1][:MAX_DIAGNOSTIC_CHARS]}")
    return output


def extract_diagnostics(language: str, log: Path, *, project: Path | None = None) -> list[str]:
    """Extract deduplicated compiler diagnostics (with optional source context) for repair."""
    patterns = DIAGNOSTIC_PATTERNS.get(language)
    if not patterns:
        raise ValueError(f"Unsupported diagnostic language: {language}")
    if not log.is_file():
        raise ValueError(f"Compilation log is missing: {log}")

    text = log.read_text(encoding="utf-8", errors="replace")
    collected = _collect_matching_lines(language, text, patterns, rust_blocks=True)
    return _attach_source_context(language, collected, project)


def test_failure_diagnostics(language: str, log: Path, *, project: Path | None = None) -> list[str]:
    """Extract compile, runtime, and assertion diagnostics from cumulative test failure logs."""
    patterns = DIAGNOSTIC_PATTERNS.get(language)
    if not patterns or not log.is_file():
        return []
    text = log.read_text(encoding="utf-8", errors="replace")
    collected = _collect_matching_lines(
        language,
        text,
        patterns,
        rust_blocks=True,
        extra_patterns=TEST_FAILURE_PATTERNS.get(language, ()),
    )
    if collected:
        return _attach_source_context(language, collected, project)
    tail = [
        line.rstrip()[:MAX_DIAGNOSTIC_CHARS]
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("$ ") and not NOISE.search(line)
    ]
    return _attach_source_context(language, tail[-TAIL_FALLBACK_LINES:], project)
