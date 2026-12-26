"""Evidence-first review. No GitHub, database or subprocess dependency."""
from __future__ import annotations

import ast
import difflib
import json
import re
import time
from dataclasses import dataclass
from itertools import islice

from .quality import lint
from .replay import MAX_BYTES, MAX_CASES, Unsupported, functions, probes, run

MAX_FILES = 32
MAX_EDITS = 10


@dataclass(frozen=True)
class Change:
    path: str
    base: str
    head: str

    def __post_init__(self):
        if not safe_path(self.path):
            raise ValueError("unsupported path")
        if max(len(self.base.encode()), len(self.head.encode())) > MAX_BYTES:
            raise ValueError("file too large")


def safe_path(path):
    return (isinstance(path, str) and len(path) <= 240
            and all(re.fullmatch(r"[\w][\w.-]*", part, re.ASCII) for part in path.split("/"))
            and path.endswith(".py"))


def diff(path, old, new):
    lines = difflib.unified_diff(old.splitlines(True), new.splitlines(True), "a/"+path, "b/"+path)
    return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)


def edit_type(old, new):
    """Only reverse narrowly identifiable changes. Never restore an entire file."""
    left, right = old.strip(), new.strip()
    if old[:len(old)-len(old.lstrip())] != new[:len(new)-len(new.lstrip())]:
        return None
    for pattern, name in [(r"<=|>=|==|!=|<|>", "Boundary comparison"),
                          (r"(?<!\*)[+*/%-](?!\*)", "Arithmetic operator"),
                          (r"\b\d+(?:\.\d+)?\b", "Numeric constant")]:
        a, b = re.findall(pattern, left), re.findall(pattern, right)
        if (a and len(a) == len(b) and sum(x != y for x, y in zip(a, b)) == 1
                and re.sub(pattern, "#", left) == re.sub(pattern, "#", right)):
            return name
    if "next(" in left and " for " in left and " if " in left:
        match = re.fullmatch(r"(\w+)\s*=\s*([\w.]+)\[(\w+)]", right)
        if match and left.startswith(match[1]+" ") and match[2] in left and match[3] in left:
            return "ID lookup changed to an index"
    return None


def find_edits(base, head):
    a, b = base.splitlines(True), head.splitlines(True)
    if max(len(a), len(b)) > 3000:
        return []
    edits = []
    for kind, i, j, k, l in difflib.SequenceMatcher(None, a, b).get_opcodes():
        if kind != "replace":
            continue
        # Extra lines can share a diff hunk with a one-character edit.
        # Align only unique matches. Do not guess between similar lines.
        if (j-i)*(l-k) > 512:
            continue
        pairs = {}
        used = {}
        for m in range(i,j):
            for n in range(k,l):
                if max(len(a[m]),len(b[n])) > 600:
                    continue
                rule = edit_type(a[m], b[n])
                if rule:
                    pairs.setdefault(n, []).append((m,rule))
                    used[m] = used.get(m,0)+1
        for n, options in sorted(pairs.items()):
            if len(options) != 1 or used[options[0][0]] != 1:
                continue
            m, rule = options[0]
            old, new = a[m], b[n]
            ending = new[len(new.rstrip("\r\n")):]
            edits.append({"line": n+1, "rule": rule, "old": new.rstrip("\r\n"),
                          "replace": old.rstrip("\r\n")+ending})
    return edits


def apply_edits(head, edits):
    lines = head.splitlines(True)
    for e in edits:
        lines[e["line"]-1] = e["replace"]
    return "".join(lines)


def matches(a, b):
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True) or (
        type(a) in (int, float) and type(b) in (int, float) and a == b)


def outcome(result, expected):
    return "value" in result and matches(result["value"], expected)


def evaluate(targets, cases):
    return [run(targets.get(c["function"]), c) for c in cases]


def score(rows, cases):
    return [outcome(x, c["expected"]) for x, c in zip(rows, cases)]


def tests_for(path, cases):
    """Generate standalone, reviewable unittest code that calls the real functions."""
    if not cases:
        return ""
    body = [
        '"""Regression checks. Review inferred expectations before adopting them."""',
        "import importlib.util", "import unittest", "import sys", "from pathlib import Path", "",
        "sys.path.insert(0, str(Path.cwd()))",
        f"spec = importlib.util.spec_from_file_location('subject', Path({path!r}))",
        "subject = importlib.util.module_from_spec(spec)",
        "sys.modules[spec.name] = subject", "spec.loader.exec_module(subject)", "",
        "class RegressionTests(unittest.TestCase):",
    ]
    for i, case in enumerate(cases):
        parts = case["function"].split(".")
        body += [f"    def test_case_{i:03d}(self):", f"        # {case['source']}"]
        obj = "subject"
        if len(parts) > 1:
            body += [f"        cls = getattr(subject, {parts[0]!r})", "        obj = object.__new__(cls)",
                     f"        vars(obj).update({case.get('state', {})!r})"]
            obj = "obj"
        body += [f"        fn = getattr({obj}, {parts[-1]!r})",
                 f"        self.assertEqual(fn(**{case['args']!r}), {case['expected']!r})", ""]
    return "\n".join(body + ["if __name__ == '__main__':", "    unittest.main()", ""])


def issue(path, line, rule, message, kind, **details):
    return dict(path=path, line=line, rule=rule, message=message, kind=kind, **details)


def review_file(change, contracts, proposed=()):
    file, base, head = change.path, change.base, change.head
    out = {"path": file, "cases": [], "findings": [], "limitations": [], "patch": "", "tests": "",
           "symbols": [], "candidate": False, "static_checked": False}
    notes, findings = out["limitations"], out["findings"]
    try:
        old = functions(base)
    except (SyntaxError, RecursionError, Unsupported, ValueError):
        notes.append("Base could not be parsed. No reference comparison.")
        old = {}
    try:
        new = functions(head)
    except SyntaxError as e:
        findings.append(issue(file, e.lineno or 1, "Syntax error", e.msg, "syntax"))
        return out
    except (RecursionError, Unsupported, ValueError):
        notes.append("Source exceeds analysis limits.")
        return out

    changed = [name for name, target in new.items() if name not in old or
               ast.dump(target.node) != ast.dump(old[name].node)]
    if head.strip():
        notices = list(islice(lint(base,head),21))
        out["static_checked"] = True
        for n in notices[:20]:
            findings.append(issue(file, n.line, n.name, n.explanation, "static"))
        if len(notices) > 20:
            notes.append("Static diagnostics limited to the first 20 per file.")
    edits = find_edits(base, head)
    # Only suggest edits inside functions analysed by the bounded evaluator.
    edited_nodes = [new[k].node for k in changed]
    edits = [e for e in edits if any(node.lineno <= e["line"] <= node.end_lineno for node in edited_nodes)]
    if len(edits) > MAX_EDITS:
        notes.append("Edit budget reached. Split this change for more coverage.")
    edits = edits[:MAX_EDITS]
    out["symbols"] = changed[:40]
    cases = []
    baseline = [c for c in contracts if c["file"] == file]
    if any(name not in new for name in old):
        notes.append("One or more functions were removed, renamed or are unsupported.")
    if not new and not head.strip() and base.strip():
        notes.append("File removed or empty. Review downstream imports.")
    for c in baseline:
        result = run(old.get(c["function"]), c)
        if not outcome(result, c["expected"]):
            notes.append("Base contract did not pass for " + c["function"] + ". Excluded from attribution.")
        else:
            cases.append({**c, "source": "contract"})
    seen = {(c["function"], json.dumps(c["args"], sort_keys=True)) for c in cases}
    for name in changed[:32]:
        if name not in old or len(cases) >= MAX_CASES:
            continue
        suggested = [{"function": name, "args": p["args"]} for p in proposed if p["function"] == name]
        for c in [*suggested, *islice(probes(name, old[name], new[name]), 16)]:
            key = (name, json.dumps(c["args"], sort_keys=True))
            if key in seen or len(cases) >= MAX_CASES:
                continue
            seen.add(key)
            result = run(old[name], c)
            if "value" in result:
                cases.append({**c, "expected": result["value"],
                              "source": "model probe" if c in suggested else "base behaviour"})
    uncovered = set(changed) - {c["function"] for c in cases}
    if uncovered:
        notes.append(f"{len(uncovered)} changed functions have no supported replay.")
    if not cases:
        if not old and new:
            notes.append("No comparable base functions. Static checks only.")
        else:
            notes.append("No executable comparison. Add base contracts or run the project tests.")
    if len(cases) == MAX_CASES:
        notes.append("Case budget reached. Other inputs may remain untested.")
    head_rows = evaluate(new, cases)
    ok = score(head_rows, cases)
    if any("skip" in r for r in head_rows):
        notes.append("Some cases are outside the supported Python subset. Skips are inconclusive.")
    failures = {i for i, passed in enumerate(ok) if not passed and "skip" not in head_rows[i]}
    bound = {i for i in failures if cases[i]["source"] == "contract"}

    def replay(selected):
        try:
            targets = functions(apply_edits(head, selected))
            return evaluate(targets, cases)
        except (SyntaxError, RecursionError, ValueError, Unsupported):
            return []

    # Remove unrelated edits. Only offer a patch if every compared case passes.
    chosen = edits.copy()
    rows = replay(chosen) if failures and edits and not any("skip" in r for r in head_rows) else []
    if rows and all(score(rows, cases)):
        for edit in edits:
            trial = [e for e in chosen if e != edit]
            alt = replay(trial)
            if alt and all(score(alt, cases)):
                chosen, rows = trial, alt
        out["candidate"] = True
        out["patch"] = diff(file, head, apply_edits(head, chosen))
    else:
        chosen, rows = [], []

    attributed = set()
    for edit in edits:
        affected = set()
        if edit in chosen:
            without = replay([e for e in chosen if e != edit])
            affected = {i for i in failures if without and "skip" not in without[i]
                        and not outcome(without[i], cases[i]["expected"])}
        attributed |= affected
        kind = "contract" if affected & bound else "difference" if affected else "inspect"
        msg = "Check whether this change is intentional. No replay isolated this edit."
        if affected:
            idx = min(affected & bound or affected)
            c, actual = cases[idx], head_rows[idx]
            inputs = ", ".join(f"{k}={v!r}" for k,v in c["args"].items())[:115]
            expected = repr(c["expected"])[:90]
            result = ("raised " + actual["error"] if "error" in actual
                      else "returned " + repr(actual["value"])[:90])
            reference = "the contract requires" if idx in bound else "the original returned"
            msg = f"For {inputs or 'an empty input'}, the change {result}. " + reference.capitalize() + f" {expected}."
        findings.append(issue(file, edit["line"], edit["rule"], msg, kind, before=edit["old"],
                              after=edit["replace"].rstrip("\r\n") if edit in chosen else "",
                              cases=sorted(affected)))
    for name in sorted({cases[i]["function"] for i in failures-attributed}):
        indexes = {i for i in failures-attributed if cases[i]["function"] == name}
        line = new[name].node.lineno if name in new else 1
        findings.append(issue(file, line, "Changed result", name + " disagrees with its reference.",
                              "contract" if bound & indexes else "difference", cases=sorted(indexes)))
    out["cases"] = [dict(c, head=r, passed=state, candidate=rows[i] if rows else None)
                    for i, (c, r, state) in enumerate(zip(cases, head_rows, ok))]
    out["tests"] = tests_for(file, cases)
    return out


def review(changes, contracts=(), *, memory=(), advisor=None, policy=None, limitations=(), context=""):
    start = time.monotonic()
    if len(changes) > MAX_FILES:
        raise ValueError("too many files")
    reports, notes = [], list(limitations)
    for change in changes:
        suggestions, model_notes = [], []
        related = [m for m in memory if m["path"] == change.path][:6]
        if advisor:
            try:
                suggestions, model_notes = advisor(change, related, context)
            except Exception:
                notes.append(change.path + " · Model unavailable or invalid. Deterministic review only.")
        try:
            file = review_file(change, contracts, suggestions)
        except (RecursionError, OverflowError, Unsupported):
            notes.append(change.path + " · Complexity budget exceeded.")
            continue
        for msg in model_notes:
            file["findings"].append(issue(change.path, msg["line"], "Model observation", msg["note"], "advisory"))
        for f in file["findings"]:
            matches_ = [m for m in related if m["rule"] == f["rule"]]
            f["memory"] = [{"decision": m["decision"], "note": m["note"]} for m in matches_[:3]]
            if policy:
                f["priority"] = policy(f)
        if policy:
            file["findings"].sort(key=lambda f: -f["priority"])
        reports.append(file)
    findings = [f for file in reports for f in file["findings"]]
    counts = {"contract": 0, "static": 0, "difference": 0, "inspect": 0, "syntax": 0, "advisory": 0}
    for i, f in enumerate(findings):
        f["id"] = i
        counts[f["kind"]] += 1
    cases = [c for file in reports for c in file["cases"]]
    skipped = sum("skip" in c["head"] for c in cases)
    failed = sum(not c["passed"] and "skip" not in c["head"] for c in cases)
    if not reports:
        notes.append("No supported Python changes.")
    status = ("attention" if counts["syntax"] or counts["contract"] else
              "review" if findings else "limited" if notes or any(f["limitations"] for f in reports)
              else "clear")
    return {"static_files": sum(f["static_checked"] for f in reports),
            "status": status, "files": reports, "counts": counts, "limitations": notes,
            "total": len(cases), "failed": failed, "skipped": skipped,
            "passed": len(cases)-failed-skipped, "duration_ms": round((time.monotonic()-start)*1000),
            "mode": "bounded Python subset", "policy": bool(policy)}
