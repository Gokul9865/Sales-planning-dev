"""
Restricted execution of LLM-generated pandas code.

Defence in depth (NOT a full security boundary - production should run this in an
isolated container, or be replaced by the Fabric Data Agent):
  * static AST checks: no imports, no dunder/private names or attributes, no
    eval/exec/open/getattr/..., no pandas readers/writers (read_*/to_* except
    to_dict/to_list/to_frame), no .query/.eval (string expression engines);
  * restricted builtins, read-only COPIES of the data frames;
  * wall-clock timeout; output size limits.
The code must assign its answer to a variable named `result`.
"""
from __future__ import annotations

import ast
import concurrent.futures
import math

import pandas as pd

FORBIDDEN_NAMES = {"eval", "exec", "open", "compile", "__import__", "globals", "locals", "getattr", "setattr",
                   "delattr", "vars", "input", "breakpoint", "exit", "quit", "help", "memoryview", "type", "object",
                   "super", "classmethod", "staticmethod", "property", "dir", "id", "hash", "iter", "next"}
ALLOWED_TO = {"to_dict", "to_list", "to_frame", "tolist"}
FORBIDDEN_ATTRS = {"query", "eval", "pipe", "apply_async", "system", "popen", "io", "os", "sys", "builtins",
                   "subprocess", "options", "set_option", "api", "plotting"}
SAFE_BUILTINS = {n: __builtins__[n] if isinstance(__builtins__, dict) else getattr(__builtins__, n) for n in (
    "len", "sum", "min", "max", "round", "sorted", "abs", "range", "list", "dict", "set", "tuple", "enumerate", "zip",
    "float", "int", "str", "bool", "any", "all", "map", "filter", "reversed", "isinstance", "ValueError", "KeyError")}
MAX_ROWS = 200


class SandboxError(Exception):
    pass


def check_code(code: str) -> None:
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        raise SandboxError(f"Syntax error: {exc}") from exc
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            raise SandboxError("Imports are not allowed (pandas is available as pd)")
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            raise SandboxError("global/nonlocal are not allowed")
        if isinstance(node, ast.Name) and (node.id in FORBIDDEN_NAMES or node.id.startswith("_")):
            raise SandboxError(f"Name '{node.id}' is not allowed")
        if isinstance(node, ast.Attribute):
            a = node.attr
            if a.startswith("_") or a in FORBIDDEN_ATTRS or a.startswith("read_") or \
                    (a.startswith("to_") and a not in ALLOWED_TO):
                raise SandboxError(f"Attribute '{a}' is not allowed")
    if not any(isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "result" for t in n.targets)
               for n in ast.walk(tree)):
        raise SandboxError("The code must assign its answer to `result`")


def _jsonable(v):
    if isinstance(v, float):
        return None if math.isnan(v) or math.isinf(v) else round(v, 4)
    if hasattr(v, "item"):
        return _jsonable(v.item())
    return v


def serialise(result) -> dict:
    """result -> {"kind": table|value|dict, "columns", "rows", "truncated"}."""
    if isinstance(result, pd.Series):
        result = result.reset_index() if result.index.name or not isinstance(result.index, pd.RangeIndex) else result.to_frame()
    if isinstance(result, pd.DataFrame):
        df = result.reset_index() if not isinstance(result.index, pd.RangeIndex) else result
        df.columns = [" / ".join(map(str, c)) if isinstance(c, tuple) else str(c) for c in df.columns]
        rows = [{k: _jsonable(v) for k, v in r.items()} for r in df.head(MAX_ROWS).to_dict("records")]
        return {"kind": "table", "columns": list(df.columns), "rows": rows, "row_count": len(df),
                "truncated": len(df) > MAX_ROWS}
    if isinstance(result, dict):
        return {"kind": "dict", "value": {str(k): _jsonable(v) for k, v in list(result.items())[:200]}}
    if isinstance(result, (list, tuple)):
        return {"kind": "list", "value": [_jsonable(v) for v in list(result)[:200]]}
    return {"kind": "value", "value": _jsonable(result)}


def run_code(code: str, frames: dict, helpers: dict, timeout: float = 15.0) -> dict:
    check_code(code)
    env = {"__builtins__": SAFE_BUILTINS, "pd": pd, **{k: v.copy() for k, v in frames.items()}, **helpers}

    def _exec():
        exec(compile(code, "<analysis>", "exec"), env)  # noqa: S102 - restricted, checked above
        if "result" not in env:
            raise SandboxError("No `result` was produced")
        return serialise(env["result"])

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    fut = pool.submit(_exec)
    try:
        return fut.result(timeout=timeout)
    except concurrent.futures.TimeoutError as exc:
        raise SandboxError(f"Analysis exceeded {timeout:.0f}s") from exc
    except SandboxError:
        raise
    except Exception as exc:  # error inside generated code -> reported back to the agent for a retry
        raise SandboxError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        pool.shutdown(wait=False)
