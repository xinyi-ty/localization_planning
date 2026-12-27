"""Thin HTTP client for codegraph_api; does not spawn or manage the Node process."""

import json
from collections.abc import Callable
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps
from pathlib import Path, PurePosixPath
from typing import ParamSpec, TypeVar
from urllib import error, request

SymbolIdentity = tuple[str, str, int]
_P = ParamSpec("_P")
_R = TypeVar("_R")
IndexIdentity = tuple[str, str, int, str]


def symbol_key(value: dict) -> dict:
    """Extract the canonical (name, filePath, startLine) symbol key from a candidate or node."""
    if not isinstance(value, dict) or not {"name", "filePath", "startLine"} <= value.keys():
        raise ValueError("Symbol reference must contain name, filePath, and startLine")
    name, file, line = value["name"], value["filePath"], value["startLine"]
    if not isinstance(name, str) or not name.strip() or not isinstance(file, str) or not file:
        raise ValueError("Symbol name and filePath must be non-empty strings")
    path = PurePosixPath(file)
    if path.is_absolute() or ".." in path.parts or "\\" in file or ":" in file or path.as_posix() != file:
        raise ValueError("filePath must be a normalized repository-relative POSIX path")
    if type(line) is not int or line < 1:
        raise ValueError("startLine must be a positive integer")
    return {"name": name, "filePath": file, "startLine": line}


def symbol_identity(value: dict) -> SymbolIdentity:
    key = symbol_key(value)
    return key["filePath"], key["name"], key["startLine"]


def index_key(value: dict) -> dict:
    """Preserve upstream symbolId disambiguation metadata for colliding symbols."""
    key = symbol_key(value)
    if "symbolId" in value:
        token = value["symbolId"]
        if not isinstance(token, str) or not token:
            raise ValueError("symbolId must be a non-empty string")
        key["symbolId"] = token
    return key


def index_identity(value: dict) -> IndexIdentity:
    key = index_key(value)
    return key["filePath"], key["name"], key["startLine"], key.get("symbolId", "")


def rebase_key(value: dict, from_root: str | Path, to_root: str | Path) -> dict:
    """Rebase a public symbol key between repository and test-directory roots."""
    key = symbol_key(value)
    origin, target = Path(from_root).resolve(strict=True), Path(to_root).resolve(strict=True)
    path = (origin / key["filePath"]).resolve(strict=True)
    if not path.is_file() or not path.is_relative_to(origin) or not path.is_relative_to(target):
        raise ValueError("Symbol path escapes project or index root")
    return {**key, "filePath": path.relative_to(target).as_posix()}


_request_cache = ContextVar("localization_graph_cache", default=None)


def request_scope(function: Callable[_P, _R]) -> Callable[_P, _R]:
    """Cache read-only graph queries within a single public API call."""

    @wraps(function)
    def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        token = _request_cache.set({})
        try:
            return function(*args, **kwargs)
        finally:
            _request_cache.reset(token)

    return wrapped


class GraphError(RuntimeError):
    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code, self.details = code, details or {}


class CodeGraph:
    def __init__(self, config):
        if not isinstance(config, dict) or not {"base_url", "timeout_seconds"} <= config.keys():
            raise ValueError("CodeGraph config requires base_url and timeout_seconds")
        self.base_url = config["base_url"]
        self.timeout = config["timeout_seconds"]
        if (
            not isinstance(self.base_url, str)
            or not self.base_url.startswith(("http://", "https://"))
            or type(self.timeout) not in {int, float}
            or self.timeout <= 0
        ):
            raise ValueError("Invalid CodeGraph base_url or timeout_seconds")
        self.base_url = self.base_url.rstrip("/")

    def call(self, method, root, **parameters):
        cache = _request_cache.get()
        # File-level content reads verify live disk state and must bypass cache.
        reusable = method in {
            "getAllFunctions",
            "getCallees",
            "getLocation",
            "getTypeContext",
            "getDependencies",
            "getFileImports",
            "getFileSymbols",
        } or (method == "getContent" and parameters.get("input", {}).get("kind") != "file")
        key = (id(self), str(root), method, json.dumps(parameters, sort_keys=True))
        if cache is not None and reusable and key in cache:
            return deepcopy(cache[key])
        result = self._call_uncached(method, root, **parameters)
        if cache is not None and reusable:
            cache[key] = deepcopy(result)
        if cache is not None and method in {"sync", "initialize"}:
            for old in list(cache):
                if old[:2] == key[:2]:
                    del cache[old]
        return result

    def _call_uncached(self, method, root, **parameters):
        body = {"projectRoot": str(root), **parameters}
        req = request.Request(
            self.base_url + "/" + method,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with request.urlopen(req, timeout=self.timeout) as response:
                return json.load(response)
        except error.HTTPError as exc:
            try:
                detail = json.loads(exc.read()).get("error", {})
            except (ValueError, UnicodeError):
                detail = {}
            raise GraphError(
                detail.get("code", "HTTP_ERROR"), detail.get("message", "HTTP " + str(exc.code)), detail
            ) from exc
        except (error.URLError, TimeoutError, OSError) as exc:
            raise GraphError("GRAPH_CONNECTION_ERROR", "CodeGraph connection failed or timed out") from exc
        except (ValueError, UnicodeError) as exc:
            raise GraphError("GRAPH_PROTOCOL_ERROR", "CodeGraph did not return valid JSON") from exc

    def prepare(self, root, language):
        """Sync an existing index or initialize a new one for the given language."""
        try:
            result = self.call("sync", root)
        except GraphError as exc:
            if exc.code != "NOT_INITIALIZED":
                raise
            try:
                result = self.call(
                    "initialize", root, options={"language": ["cpp", "c"] if language == "cpp" else language}
                )
            except GraphError as initialized:
                if initialized.code != "ALREADY_INITIALIZED":
                    raise
                result = self.call("sync", root)
        if (
            not isinstance(result, dict)
            or result.get("success") is False
            or any(result.get(k) for k in ("filesErrored", "errors", "failedFilePaths"))
        ):
            raise GraphError("GRAPH_INDEX_ERROR", "CodeGraph index did not complete cleanly")

    def function_keys(self, root):
        return self.call("getAllFunctions", root)

    def functions(self, root):
        """Fetch function spans while preserving upstream disambiguation and testIdentity metadata."""
        nodes = []
        for row in self.function_keys(root):
            result = self.content(root, node=row)
            node = result["node"]
            if "testIdentity" in result:
                node["testIdentity"] = result["testIdentity"]
            node["spans"] = result["spans"]
            nodes.append({**node, **row})
        return nodes

    def callees(self, root, node):
        return self.call("getCallees", root, key=index_key(node))

    def type_context(self, root, node):
        return self.call("getTypeContext", root, key=index_key(node))

    def location(self, root, node):
        return self.call("getLocation", root, key=index_key(node))

    def content(self, root, node=None, file=None):
        selector = {"kind": "file", "filePath": file} if file is not None else index_key(node)
        result = self.call("getContent", root, input=selector)
        if node is not None:
            result = {**result, "node": {**result["node"], **selector}}
        return result

    def file_imports(self, root: Path, file: str) -> dict:
        """Query structured imports and resolution status for a single file."""
        return self.call("getFileImports", root, filePath=file)

    def file_symbols(self, root: Path, file: str) -> dict:
        """Query all symbols and module-level top-level blocks for a single file."""
        return self.call("getFileSymbols", root, filePath=file)
