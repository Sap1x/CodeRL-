"""Immutable Git inputs and explicit, opt-in full test runs for the local CLI."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import uuid

from .engine import MAX_FILES, Change, safe_path
from .replay import MAX_BYTES, parse_contracts

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples" / "refunds"


def example():
    files = [(EXAMPLES / rev / "orders.py").read_text() for rev in ("base","head")]
    return [Change("orders.py", *files)], parse_contracts((EXAMPLES/"base/.coderl.json").read_text())


def fingerprint(changes, contracts):
    data = json.dumps([[vars(c) for c in changes], contracts], sort_keys=True).encode()
    return hashlib.sha256(data).hexdigest()


def git(repo, *args, stdin=None):
    p = subprocess.run(["git","-C",str(repo),*args], input=stdin, capture_output=True, timeout=30)
    if p.returncode:
        raise ValueError("Git operation failed: " + args[0] + ". Check repository, refs and paths.")
    return p.stdout


def commit(repo, ref):
    return git(repo, "rev-parse", "--verify", "--end-of-options", ref+"^{commit}").decode().strip()


def blob(repo, revision, path, optional=False, limit=MAX_BYTES):
    obj = revision + ":" + path
    if optional and not git(repo, "ls-tree", "-z", revision, "--", path):
        return ""
    size = int(git(repo, "cat-file", "-s", obj))
    if size > limit:
        raise ValueError("file too large")
    return git(repo, "cat-file", "blob", obj).decode()


def git_changes(repo, base, head):
    oldref, newref = commit(repo, base), commit(repo, head)
    base = git(repo, "merge-base", oldref, newref).decode().strip()
    data = git(repo, "diff", "--name-status", "-z", "--no-renames", "--no-ext-diff",
               "--no-textconv", base, newref, "--").split(b"\0")
    changes, notes, skipped = [], [], 0
    for status, raw in zip(data[::2], data[1::2]):
        path = raw.decode(errors="replace")
        if status not in (b"A", b"D", b"M") or not safe_path(path) or len(changes) >= MAX_FILES:
            skipped += 1
            continue
        try:
            changes.append(Change(path, "" if status == b"A" else blob(repo, base, path),
                                  "" if status == b"D" else blob(repo, newref, path)))
        except (ValueError, UnicodeError):
            skipped += 1
    if skipped:
        notes.append(f"{skipped} file(s) outside review scope or size budget.")
    contracts = parse_contracts(blob(repo, base, ".coderl.json", True, 65536) or "[]")
    return changes, contracts, notes, base, newref


def export(report, directory):
    destination = Path(directory)
    destination.mkdir(exist_ok=True, parents=True)
    outputs = {"report.json": json.dumps(report, indent=2) + "\n",
               "candidate.patch": "".join(file["patch"] for file in report["files"])}
    for i, file in enumerate(report["files"]):
        if file["tests"]:
            outputs[f"test_coderl_{i:02}.py"] = file["tests"]
    if any(destination.joinpath(name).exists() for name in outputs):
        raise ValueError("output already exists, choose a new export directory")
    for name, content in outputs.items():
        with (destination/name).open("x", encoding="utf-8") as f:
            f.write(content)


def snapshot(repo, ref, target):
    """Copy regular blobs only, without git hooks, symlinks or submodules."""
    tree = git(repo, "ls-tree", "-rlz", ref)
    files, size = [], 0
    for entry in tree.split(b"\0"):
        if not entry:
            continue
        prefix, path = entry.split(b"\t", 1)
        mode, kind, sha, length = prefix.split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise ValueError("suite snapshot requires regular files")
        decoded = path.decode("utf-8")
        if any(p in ("", "..", ".", ".git") for p in decoded.split("/")):
            raise ValueError("unexpected path")
        size += int(length)
        files.append((decoded, sha.decode()))
        if size > 48_000_000 or len(files) > 5000:
            raise ValueError("snapshot exceeds suite limits")
    result = git(repo, "cat-file", "--batch", stdin=("\n".join(x[1] for x in files)+"\n").encode()) if files else b""
    stream = io.BytesIO(result)
    for path, sha in files:
        oid, kind, length = stream.readline().split()
        if oid.decode() != sha or kind != b"blob":
            raise ValueError("invalid Git snapshot")
        dest = target/path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(stream.read(int(length)))
        if stream.read(1) != b"\n":
            raise ValueError("incomplete Git snapshot")


def docker_run(root, image, generated):
    """No host mounts or credentials. Only the local CLI calls a Docker daemon."""
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for f in root.rglob("*"):
            if f.is_file():
                tar.add(f, arcname=f.relative_to(root), recursive=False)
    name = "coderl-" + uuid.uuid4().hex
    cmd = ["docker","run","--rm","--name",name,"--pull=never","--network=none","--read-only",
           "--pids-limit=64","--memory=512m","--cpus=1","--cap-drop=ALL",
           "--security-opt=no-new-privileges","--user=65534:65534","--log-driver=none",
           "--tmpfs=/work:rw,nosuid,nodev,noexec,size=128m,mode=1777","--workdir=/work",
           "--env=HOME=/work","--env=PYTHONDONTWRITEBYTECODE=1","--entrypoint=/bin/sh","-i",image,
           "-ec","tar -xf - && " + ("python -m unittest discover -s /work -p 'test_coderl_*.py'"
                                     if generated else "python -m pytest -q -p no:cacheprovider")]
    try:
        p = subprocess.run(cmd, input=archive.getvalue(), timeout=100,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "passed" if not p.returncode else "failed" if p.returncode == 1 else f"inconclusive ({p.returncode})"
    except subprocess.TimeoutExpired:
        return "timeout"
    finally:
        subprocess.run(["docker","rm","-f",name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)


def verify_suite(repo, base, head, report, image):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./:_@-]+", image):
        raise ValueError("use a prebuilt local image with Python, tar, pytest and project dependencies")
    patch = "".join(f["patch"] for f in report["files"])
    runs = {}
    for stage, ref in (("base", base), ("head", head), ("candidate", head)):
        if stage == "candidate" and not patch:
            continue
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot(repo, ref, root)
            if stage == "candidate":
                git(root, "apply", "--no-index", "-", stdin=patch.encode())
            runs[stage] = {"suite": docker_run(root, image, False)}
            for i, file in enumerate(report["files"]):
                if file["tests"]:
                    with (root/f"test_coderl_{i:02}.py").open("x") as f:
                        f.write(file["tests"])
            if any(f["tests"] for f in report["files"]):
                runs[stage]["generated"] = docker_run(root, image, True)
    return runs
