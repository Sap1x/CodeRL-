"""Diff-aware, non-executing checks for new Python code."""
from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass

from .replay import MAX_BYTES, Unsupported


@dataclass(frozen=True)
class Notice:
    line: int
    name: str
    explanation: str
    key: str


def inspect_source(tree):
    """Keep values out of messages. They could contain customer data."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            for default in [*node.args.defaults, *node.args.kw_defaults]:
                if isinstance(default, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)):
                    yield Notice(default.lineno, "Shared mutable default",
                                 "This object is shared across calls. Use a sentinel and create it inside the function if calls should be independent.",
                                 getattr(node, "name","lambda") + ast.dump(default))
        if isinstance(node, (ast.If, ast.While, ast.Assert, ast.IfExp)) and isinstance(node.test, ast.Tuple):
            if node.test.elts and not any(isinstance(x,ast.Starred) for x in node.test.elts):
                yield Notice(node.test.lineno, "Always-true tuple",
                             "A nonempty tuple is truthy even if its elements are false. Check the comma or use an explicit condition.",
                             ast.dump(node.test))
        if isinstance(node, ast.Dict):
            seen = set()
            for item in node.keys:
                if isinstance(item, ast.Constant):
                    if item.value in seen:
                        yield Notice(item.lineno, "Repeated dictionary key",
                                     "A later entry overwrites an earlier value for the same key. Check which value should survive.",
                                     ast.dump(item))
                    seen.add(item.value)
        if isinstance(node, ast.Compare):
            for op, lhs, rhs in zip(node.ops, [node.left, *node.comparators], node.comparators):
                if isinstance(op,(ast.Is,ast.IsNot)) and any(
                        isinstance(v,ast.Constant) and type(v.value) in (str, bytes, float, int)
                        for v in (lhs,rhs)):
                    yield Notice(node.lineno, "Literal identity comparison",
                                 "Identity is not a value comparison. Use == or != when the value matters.",
                                 ast.dump(node))
                    break
        if isinstance(node, ast.Try):
            for stmt in node.finalbody:
                if isinstance(stmt, ast.Return):
                    yield Notice(stmt.lineno, "Return in finally",
                                 "Returning from finally can discard an active exception or override an earlier return.",
                                 ast.dump(stmt))
        for field in ("body","orelse","finalbody"):
            block = getattr(node,field,[])
            if isinstance(block,list):
                for prev, stmt in zip(block,block[1:]):
                    if isinstance(prev,(ast.Return, ast.Raise, ast.Continue, ast.Break)):
                        yield Notice(stmt.lineno, "Unreachable statement",
                                     "The preceding statement exits this block. Verify the indentation or remove dead code.",
                                     ast.dump(stmt))
                        break


def lint(base, head):
    """Suppress existing findings even when a source edit shifts their line numbers."""
    def inspect(src):
        if len(src.encode()) > MAX_BYTES:
            raise Unsupported
        parsed = ast.parse(src)
        if sum(1 for _ in ast.walk(parsed)) > 12000:
            raise Unsupported
        return inspect_source(parsed)
    try:
        existing = Counter((n.name,n.key) for n in inspect(base))
    except (SyntaxError,RecursionError,ValueError,Unsupported):
        existing = Counter()
    for n in inspect(head):
        key = (n.name,n.key)
        if existing[key]:
            existing[key]-=1
        else:
            yield n
