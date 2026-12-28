"""Lease one durable job at a time. Scale with independent worker processes."""
import json
import logging
import os
import threading
import time

import httpx

from . import github
from .engine import Change, review
from .intelligence import advise, load_policy
from .replay import parse_contracts
from .sources import example

LOG = logging.getLogger("coderl")
LOCAL = "local:workspace"


def execute(store, job):
    repo, payload = job["repo"], job["payload"]
    memory = store.memory(repo)
    model_repos = {r.strip().lower() for r in os.getenv("CODERL_MODEL_REPOS","").split(",")}
    advisor = advise if os.getenv("CODERL_MODEL_URL") and repo in model_repos else None
    opts = dict(memory=memory, advisor=advisor, policy=load_policy(repo))
    if job["kind"] == "example":
        return review(*example(), **opts), ""
    if job["kind"] == "manual":
        changes = [Change(**f) for f in payload["changes"]]
        return review(changes, parse_contracts(json.dumps(payload["contracts"])), **opts), ""
    if repo not in github.repositories():
        raise ValueError("repository no longer enabled")
    with github.client_for(job) as client:
        gh = github.GitHub(job, client)
        if job["kind"] == "workflow_run":
            return gh.failures(), ""
        changes, contracts, notes, context = gh.pull(bool(advisor))
        result = review(changes, contracts, limitations=notes, context=context, **opts)
        if os.getenv("CODERL_PUBLISH_CHECKS") == "1":
            return result, gh.publish(result)
        gh.check_fresh()
        return result, ""


def process(store):
    job = store.claim(lease_seconds=1200)
    if not job:
        return False
    then = time.monotonic()
    try:
        result, url = execute(store, job)
        result["elapsed_ms"] = int((time.monotonic()-then)*1000)
        store.complete(job, result, published=url)
    except github.Superseded:
        store.complete(job, {"status":"superseded","limitations":["This pull request has changed or closed."]})
    except (github.RemoteError, httpx.HTTPError) as e:
        status = getattr(e, "status", 0)
        retry = not status or status in (403,429) or status >= 500
        store.complete(job, error="GitHub request failed" + (f" ({status})" if status else ""), retry=retry)
    except Exception as exc:
        # Do not log arbitrary diffs, model replies, URLs, tokens or contract contents.
        LOG.warning("Review %s failed (%s)", job["id"], type(exc).__name__)
        store.complete(job, error=f"{type(exc).__name__} · Check inputs and worker configuration.")
    return True


def loop(store, stop: threading.Event):
    while not stop.is_set():
        try:
            if not process(store):
                stop.wait(.6)
        except Exception as e:
            LOG.error("Worker cycle failed (%s)", type(e).__name__)
            stop.wait(3)
