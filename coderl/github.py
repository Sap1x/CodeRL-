"""GitHub App boundaries. Installation tokens are short lived and never queued."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import quote, urlsplit

import httpx

from .engine import Change, MAX_FILES, safe_path
from .replay import MAX_BYTES, parse_contracts
from .triage import triage

API = "https://api.github.com"
VERSION = "2026-03-10"
SHA = re.compile(r"[0-9a-f]{40}")
REPO = re.compile(r"[a-z0-9-]+/[a-z0-9_.-]+")


class Superseded(Exception):
    pass


class RemoteError(Exception):
    def __init__(self, status):
        self.status = status
        super().__init__(f"GitHub returned {status}")


def valid_signature(secret, body, signature):
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return bool(secret and signature and signature.isascii() and hmac.compare_digest(expected, signature))


def repositories():
    values = {v.strip().lower() for v in os.getenv("CODERL_REPOS", "").split(",") if v.strip()}
    if any(not REPO.fullmatch(v) or v.endswith(("/", "/.", "/..")) for v in values):
        raise ValueError("invalid repository allowlist")
    return values


def number(n):
    if type(n) != int or n < 1 or n >= 2**63:
        raise ValueError("expected positive identifier")
    return n


def event(store, name, data, delivery, allowed):
    if name == "ping":
        return {"ping": True}
    if name not in {"pull_request", "workflow_run"}:
        return {"ignored": True}
    repo = data["repository"]["full_name"].lower()
    if repo not in allowed:
        return {"ignored": True}
    install = number(data["installation"]["id"])
    payload = {"installation": install, "repo_id": number(data["repository"]["id"])}
    if name == "pull_request":
        if data["action"] not in ("opened", "synchronize", "reopened", "ready_for_review"):
            return {"ignored": True}
        pr = data["pull_request"]
        if pr.get("draft"):
            return {"ignored": True}
        ref = pr["head"]["sha"]
        base = pr["base"]["sha"]
        if not SHA.fullmatch(base):
            raise ValueError
        ident = number(data["number"])
        payload.update(number=ident, base=base)
        suffix = str(ident) + ":" + base
        title = f"#{ident} · {pr['title'][:150]}"
    else:
        run = data["workflow_run"]
        if data["action"] != "completed" or run["conclusion"] not in ("failure","timed_out"):
            return {"ignored": True}
        ref = run["head_sha"]
        ident, attempt = number(run["id"]), number(run["run_attempt"])
        payload.update(run=ident, attempt=attempt)
        suffix = f"{ident}:{attempt}"
        title = "CI · " + str(run.get("name") or "Failed workflow")[:160]
    if not SHA.fullmatch(ref) or not re.fullmatch(r"[\w-]{1,100}", delivery, re.ASCII):
        raise ValueError("invalid delivery")
    key = f"{install}:{repo}:{name}:{suffix}:{ref}"
    rid, created = store.enqueue(repo, name, title, ref, payload, key=key, delivery=delivery)
    return {"id": rid, "queued": created}


def installation_token(payload, client):
    import jwt
    ts = int(time.time())
    key = Path(os.environ["GITHUB_PRIVATE_KEY_FILE"]).read_bytes()
    signed = jwt.encode({"iat": ts-60, "exp": ts+480, "iss": os.environ["GITHUB_APP_ID"]},
                        key, algorithm="RS256")
    res = client.post(f"/app/installations/{number(payload['installation'])}/access_tokens",
                      headers={"Authorization": "Bearer "+signed},
                      json={"repository_ids": [number(payload["repo_id"])]})
    if res.status_code != 201:
        raise RemoteError(res.status_code)
    return res.json()["token"]


class GitHub:
    def __init__(self, job, client):
        self.job = job
        self.client = client
        self.prefix = "/repos/" + job["repo"]
        self.data = job["payload"]

    def get(self, path, *, params=None, limit=3_000_000, raw=False, optional=False):
        headers = {"Accept": "application/vnd.github.raw+json"} if raw else {}
        with self.client.stream("GET", self.prefix + path, params=params, headers=headers) as res:
            if res.status_code == 404 and optional:
                return None
            if res.status_code != 200:
                raise RemoteError(res.status_code)
            buf = bytearray()
            for chunk in res.iter_bytes(16384):
                if len(buf) + len(chunk) > limit:
                    raise ValueError("GitHub response too large")
                buf.extend(chunk)
        return buf.decode("utf-8") if raw else json.loads(buf)

    def contents(self, path, ref, optional=False, limit=MAX_BYTES):
        return self.get("/contents/"+quote(path, safe="/"), params={"ref": ref},
                        raw=True, limit=limit, optional=optional)

    def check_fresh(self):
        current = self.get(f"/pulls/{self.data['number']}")
        if (current["state"] != "open" or current.get("draft")
                or current["head"]["sha"] != self.job["revision"]
                or current["base"]["sha"] != self.data["base"]):
            raise Superseded

    def pull(self, with_context=False):
        self.check_fresh()
        head = self.job["revision"]
        comparison = self.get(f"/compare/{self.data['base']}...{head}", params={"per_page": 1})
        base = comparison["merge_base_commit"]["sha"]
        if not SHA.fullmatch(base):
            raise ValueError
        listing = self.get(f"/pulls/{self.data['number']}/files", params={"per_page":100})
        notes, changes = [], []
        if len(listing) >= 100:
            notes.append("Only the first 100 file entries were examined.")
        for item in listing:
            path = item["filename"]
            if not safe_path(path):
                notes.append("Skipped a non-Python or unsupported path.")
                continue
            if len(changes) >= MAX_FILES:
                notes.append("File budget reached.")
                break
            if item["status"] not in ("modified", "added", "removed"):
                notes.append(path+" · Rename or copy requires manual review.")
                continue
            try:
                old = "" if item["status"] == "added" else self.contents(path, base)
                new = "" if item["status"] == "removed" else self.contents(path, head)
                changes.append(Change(path, old, new))
            except (UnicodeError, ValueError):
                notes.append(path+" · Unsupported size or encoding.")
        contracts = parse_contracts(self.contents(".coderl.json", base, True, 65536) or "[]")
        context = ""
        if with_context:
            context = self.contents(".coderl/context.md", base, True, 32000) or ""
        return changes, contracts, notes, context

    def publish(self, result):
        self.check_fresh()
        sha, rid = self.job["revision"], self.job["id"]
        previous = self.get(f"/commits/{sha}/check-runs", params={"check_name":"CodeRL++","per_page":100})
        for check in previous["check_runs"]:
            if (check.get("external_id") == rid and check.get("status") == "completed"
                    and str(check.get("app", {}).get("id")) == os.getenv("GITHUB_APP_ID")):
                return check["html_url"]
        annotations = []
        for file in result["files"]:
            for f in file["findings"]:
                if f["kind"] == "advisory":
                    continue
                line = max(1, f["line"])
                annotations.append({"path": f["path"], "start_line": line, "end_line": line,
                                    "annotation_level": "warning" if f["kind"] in ("contract","syntax") else "notice",
                                    "title": f["rule"], "message": {
                                        "contract": "A trusted base contract failed. Inspect the case in CodeRL++.",
                                        "difference": "Behaviour differs from the base. Check intended behaviour.",
                                        "syntax": "The changed file could not be parsed as Python.",
                                        "inspect": "Inspect this change. No replay isolated it.",
                                        "static": f["message"],
                                    }[f["kind"]]})
        # Never auto-approve a merge or post source, model text or customer inputs.
        summary = (f"Static checks · {result['static_files']} files, {result['counts']['static']} observations.\n\n"
                   f"**{result['passed']} passed · {result['failed']} changed · {result['skipped']} skipped**"
                   f" across {len(result['files'])} Python file(s).\n\n"
                   f"{len(result['limitations'])+sum(len(f['limitations']) for f in result['files'])} scope limitations. "
                   "Only the first 50 deterministic findings are annotated. "
                   "Review candidate patches in the private dashboard. This is a bounded check, not full CI."
                   f"\n\nReview ID · {rid}")
        data = {"name": "CodeRL++", "external_id": rid, "head_sha": sha, "status": "completed",
                "conclusion": "neutral",
                "output": {"title": "CodeRL++ · "+result["status"], "summary": summary}}
        if annotations:
            data["output"]["annotations"] = annotations[:50]
        response = self.client.post(self.prefix + "/check-runs", json=data)
        if response.status_code != 201:
            raise RemoteError(response.status_code)
        return response.json()["html_url"]

    def failure_log(self, job_id):
        # No forwarding the installation token to signed asset hosts.
        response = self.client.get(self.prefix + f"/actions/jobs/{number(job_id)}/logs")
        if response.status_code != 302:
            return []
        target = urlsplit(response.headers["location"])
        if (target.scheme != "https" or not target.hostname or target.port not in (None,443)
                or not target.hostname.endswith((".blob.core.windows.net",".actions.githubusercontent.com"))):
            return []
        data = bytearray()
        with httpx.stream("GET", target.geturl(), timeout=8, follow_redirects=False, trust_env=False) as log:
            if log.status_code != 200:
                return []
            for chunk in log.iter_bytes(8192):
                data.extend(chunk)
                if len(data) >= 512000:
                    break
        return triage(data.decode("utf8","replace"))

    def failures(self):
        run, attempt = self.data["run"], self.data["attempt"]
        jobs = self.get(f"/actions/runs/{run}/attempts/{attempt}/jobs", params={"per_page":100})
        groups = []
        for job in jobs["jobs"]:
            if job["conclusion"] not in ("failure", "timed_out") or len(groups) >= 10:
                continue
            steps = [s["name"][:140] for s in job.get("steps", []) if s["conclusion"] in ("failure","timed_out")]
            try:
                diagnostics = self.failure_log(job["id"])
            except (httpx.HTTPError, RemoteError, ValueError, KeyError):
                diagnostics = []
            groups.append({"name":job["name"][:140], "steps":steps[:12], "diagnostics":diagnostics,
                           "url": f"https://github.com/{self.job['repo']}/actions/runs/{run}/job/{job['id']}"})
        return {"status":"attention", "ci":groups, "limitations":["Up to 10 failed jobs in the first 100. "
                "Signatures are hypotheses. Missing logs or unrecognised lines produce no diagnosis."]}


def client_for(job):
    client = httpx.Client(base_url=API, headers={"Accept":"application/vnd.github+json",
                         "X-GitHub-Api-Version":VERSION}, timeout=10, trust_env=False)
    try:
        token = installation_token(job["payload"], client)
        client.headers["Authorization"] = "Bearer " + token
        return client
    except Exception:
        client.close()
        raise
