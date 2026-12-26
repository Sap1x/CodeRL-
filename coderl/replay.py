"""Bounded evaluation of small Python functions, never import repository code.

Only JSON values and a closed set of AST operations are representable. There
is no fallback to running a user's code on the control plane. A missing
dependency, unsupported node or exceeded limit produces an explicit skip.
"""
from __future__ import annotations

import ast
import itertools
import json
import math
import operator
from dataclasses import dataclass

MAX_BYTES = 96_000
MAX_CASES = 64


class Unsupported(Exception):
    """No trustworthy result within the supported subset."""


def validate(value, depth=0):
    if depth > 5:
        raise Unsupported
    if value is None or isinstance(value, bool):
        return
    if type(value) in (int, float) and abs(value) <= 10**15 and math.isfinite(value):
        return
    if type(value) == str and len(value) <= 512:
        return
    if type(value) in (list, dict) and len(value) <= 32:
        for item in value:
            validate(item, depth + 1)
            if type(value) == dict:
                validate(value[item], depth + 1)
        return
    raise Unsupported


@dataclass(frozen=True)
class Target:
    node: ast.FunctionDef
    params: tuple[str, ...]
    method: bool


def functions(source: str) -> dict[str, Target]:
    if len(source.encode()) > MAX_BYTES:
        raise Unsupported
    tree = ast.parse(source)
    if sum(1 for _ in ast.walk(tree)) > 12000:
        raise Unsupported
    found = {}
    for owner in tree.body:
        member = isinstance(owner, ast.ClassDef)
        for node in owner.body if member else (owner,):
            if not isinstance(node, ast.FunctionDef) or node.decorator_list:
                continue
            if member and (owner.decorator_list or owner.bases or owner.keywords):
                continue
            args = node.args
            if args.posonlyargs or args.vararg or args.kwarg or args.kwonlyargs:
                continue
            names = tuple(a.arg for a in args.args)
            if member and names[:1] != ("self",):
                continue
            key = (owner.name + "." if member else "") + node.name
            found[key] = Target(node, names[int(member):], member)
    return found


OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
       ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
       ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
       ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Is: operator.is_, ast.IsNot: operator.is_not}


class Machine:
    def __init__(self, args, state):
        self.names = dict(args)
        self.state = state
        self.fuel = 512

    def read(self, node):
        self.fuel -= 1
        if self.fuel < 0:
            raise Unsupported
        if isinstance(node, ast.Constant):
            validate(node.value)
            return node.value
        if isinstance(node, ast.Name) and node.id in self.names:
            return self.names[node.id]
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "self" and node.attr in self.state:
                return self.state[node.attr]
        if isinstance(node, ast.Subscript):
            obj = self.read(node.value)
            if type(obj) not in (dict, list, str):
                raise Unsupported
            return obj[self.read(node.slice)]
        if isinstance(node, ast.IfExp):
            return self.read(node.body if self.read(node.test) else node.orelse)
        if isinstance(node, ast.UnaryOp):
            x = self.read(node.operand)
            if isinstance(node.op, ast.Not):
                return not x
            if isinstance(node.op, ast.USub) and type(x) in (int, float):
                return -x
        if isinstance(node, ast.BoolOp):
            for expr in node.values:
                result = self.read(expr)
                if bool(result) == isinstance(node.op, ast.Or):
                    return result
            return result
        if isinstance(node, ast.Compare):
            left = self.read(node.left)
            for op, right in zip(node.ops, node.comparators):
                rhs = self.read(right)
                if type(op) not in OPS:
                    raise Unsupported
                if type(op) in (ast.Is, ast.IsNot) and rhs is not None and left is not None:
                    raise Unsupported
                if not OPS[type(op)](left, rhs):
                    return False
                left = rhs
            return True
        if isinstance(node, ast.BinOp) and type(node.op) in OPS:
            a, b = self.read(node.left), self.read(node.right)
            if type(a) not in (int, float) or type(b) not in (int, float):
                raise Unsupported
            result = OPS[type(node.op)](a, b)
            validate(result)
            return result
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            if node.func.id == "len" and len(node.args) == 1:
                return len(self.read(node.args[0]))
            if node.func.id == "next" and len(node.args) == 2:
                gen, default = node.args
                if isinstance(gen, ast.GeneratorExp) and len(gen.generators) == 1:
                    comp = gen.generators[0]
                    if not isinstance(comp.target, ast.Name) or comp.is_async:
                        raise Unsupported
                    seq = self.read(comp.iter)
                    if not isinstance(seq, list):
                        raise Unsupported
                    outer = self.names
                    fallback = self.read(default)
                    try:
                        for item in seq:
                            self.names = {**outer, comp.target.id: item}
                            if all(self.read(c) for c in comp.ifs):
                                return self.read(gen.elt)
                    finally:
                        self.names = outer
                    return fallback
        raise Unsupported

    def block(self, statements):
        for node in statements:
            if isinstance(node, ast.Return):
                return True, self.read(node.value) if node.value else None
            if isinstance(node, ast.If):
                done, result = self.block(node.body if self.read(node.test) else node.orelse)
                if done:
                    return done, result
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                self.names[node.targets[0].id] = self.read(node.value)
            elif not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):
                raise Unsupported
        return False, None


def run(target: Target | None, case: dict) -> dict:
    args, state = case["args"], case.get("state", {})
    if target is None or set(target.params) != set(args) or (state and not target.method):
        return {"skip": "unsupported function or signature"}
    try:
        machine = Machine(args, state)
        value = machine.block(target.node.body)[1]
        validate(value)
        return {"value": value}
    except (Unsupported, RecursionError):
        return {"skip": "outside bounded evaluator"}
    except (ArithmeticError, TypeError, KeyError, IndexError, ValueError) as exc:
        return {"error": type(exc).__name__}


def parse_contracts(raw: str) -> list[dict]:
    """Only the trusted base supplies expectations. The head cannot rewrite them."""
    if len(raw.encode()) > 65536:
        raise ValueError("contracts too large")
    cases = json.loads(raw)
    if not isinstance(cases, list) or len(cases) > MAX_CASES:
        raise ValueError("expected up to 64 contracts")
    for c in cases:
        try:
            if (not isinstance(c, dict) or set(c) - {"file", "function", "args", "expected", "state"}
                    or not isinstance(c.get("file"), str) or not isinstance(c.get("function"), str)
                    or not isinstance(c.get("args"), dict) or not isinstance(c.get("state", {}), dict)
                    or len(json.dumps(c)) > 4096 or "expected" not in c):
                raise Unsupported
            for value in (c["args"], c.get("state", {}), c["expected"]):
                validate(value)
        except Unsupported:
            raise ValueError("invalid contract shape or value") from None
    return cases


def probes(name, before, after):
    """Generate neighbours of numeric boundaries and a few arithmetic controls."""
    if before.method or not 1 <= len(before.params) <= 4 or before.params != after.params:
        return
    seed = dict(zip(before.params, [7, 3, 2, 5]))
    yield {"function": name, "args": seed}
    seen = set()
    for target in (after, before):
        for expr in ast.walk(target.node):
            if not isinstance(expr, ast.Compare):
                continue
            for a, b in itertools.pairwise([expr.left, *expr.comparators]):
                if isinstance(b, ast.Name):
                    a, b = b, a
                if not isinstance(a, ast.Name) or a.id not in seed or not isinstance(b, ast.Constant):
                    continue
                if type(b.value) not in (int, float) or abs(b.value) > 10**10:
                    continue
                for n in (b.value, b.value - 1, b.value + 1):
                    if (a.id, n) not in seen:
                        seen.add((a.id, n))
                        yield {"function": name, "args": {**seed, a.id: n}}
    for arg in seed:
        for n in (0, 1, -1):
            yield {"function": name, "args": {**seed, arg: n}}
