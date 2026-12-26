"""Run with python -m coderl from the project root."""
import argparse
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import sys
import threading

from .engine import review
from .intelligence import advise, fit, load_policy
from .sources import example, export, git_changes, verify_suite, blob
from .store import Store
from .triage import triage
from .worker import LOCAL, loop, process


def parser():
    root = argparse.ArgumentParser(prog="python -m coderl")
    sub = root.add_subparsers(dest="cmd",required=True)
    for k in ("demo","review"):
        p = sub.add_parser(k)
        p.add_argument("--out",help="fresh directory for patch, tests and report")
        p.add_argument("--json",action="store_true")
        p.add_argument("--store",action="store_true",help="save to local dashboard")
        p.add_argument("--model",action="store_true",help="send selected code and context to configured model")
        p.add_argument("--fail-on",choices=["never","contract","difference","incomplete"],default="never")
        if k == "review":
            p.add_argument("--repo",type=Path,default=Path.cwd())
            p.add_argument("--base",required=True)
            p.add_argument("--head",default="HEAD")
            p.add_argument("--suite-image",help="also run isolated local Docker tests")
    p = sub.add_parser("serve")
    p.add_argument("--host",default="127.0.0.1")
    p.add_argument("--port",type=int,default=8777)
    p.add_argument("--external-worker",action="store_true")
    p.add_argument("--example",action="store_true")
    p = sub.add_parser("worker")
    p.add_argument("--once",action="store_true")
    p = sub.add_parser("train")
    p.add_argument("--repo",default=LOCAL)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--seed",type=int,default=17)
    p = sub.add_parser("triage")
    p.add_argument("path",type=Path)
    p = sub.add_parser("prune")
    p.add_argument("--days",type=int,required=True)
    return root


def render(report):
    print(f"CodeRL++   {report['status'].upper()}   {report['mode']}")
    print(f"Static checks · files {report['static_files']} · new diagnostics {report['counts']['static']}")
    print(f"{report['passed']} passed · {report['failed']} changed · {report['skipped']} skipped")
    for file in report["files"]:
        for f in file["findings"]:
            print(f"{file['path']}:{f['line']}  [{f['kind']}] {f['rule']}")
        for n in file["limitations"]:
            print(file["path"], "·", n)
        if file["patch"]:
            print(file["patch"])
    for note in report["limitations"]:
        print(note)
    if "suite" in report:
        print(json.dumps(report["suite"], indent=2))


def run_review(args):
    options = {}
    scope = LOCAL
    if args.cmd=="review":
        root = str(args.repo.resolve())
        scope = "local:"+args.repo.resolve().name[:60]+"-"+hashlib.sha256(root.encode()).hexdigest()[:10]
    if args.store:
        store = Store()
        options.update(memory=store.memory(scope),policy=load_policy(scope))
    if args.model:
        if not os.getenv("CODERL_MODEL_URL") or not os.getenv("CODERL_MODEL"):
            raise ValueError("configure CODERL_MODEL_URL and CODERL_MODEL before opting in")
        options.update(advisor=advise)
    if args.cmd == "demo":
        changes,contracts = example()
        from .sources import fingerprint
        head, title = fingerprint(changes, contracts), "Refund policy · Order lookup"
    else:
        changes,contracts,notes,base,head = git_changes(args.repo,args.base,args.head)
        options.update(limitations=notes)
        if args.model:
            options.update(context=blob(args.repo,base,".coderl/context.md",True,32000))
        title = f"{args.repo.resolve().name} · {base[:8]} → {head[:8]}"
    report = review(changes,contracts,**options)
    if args.cmd == "review":
        report.update(base=base,head=head)
        if args.suite_image:
            report["suite"] = verify_suite(args.repo,base,head,report,args.suite_image)
    if args.store:
        rid, _ = store.enqueue(scope,"cli",title,head,{}, immediate=True)
        store.complete({"id":rid,"attempts":1,"lease":rid},report)
    if args.out:
        export(report,args.out)
    if args.json:
        print(json.dumps(report,indent=2))
    else:
        render(report)
    if "suite" in report and any(value!="passed" for v in report["suite"].values() for value in v.values()):
        return 1
    if args.fail_on != "never":
        if report["status"] == "attention":
            return 1
        if args.fail_on != "contract" and report["failed"]:
            return 1
        if args.fail_on == "incomplete" and (report["status"] != "clear" or not report["total"]):
            return 1
    return 0


def main():
    args = parser().parse_args()
    if args.cmd in ("review","demo"):
        return run_review(args)
    if args.cmd == "triage":
        with args.path.open("rb") as f:
            print(json.dumps(triage(f.read(512000).decode(errors="replace")),indent=2))
        return 0
    store = Store()
    if args.cmd == "prune":
        print("Reviews removed:",store.prune(args.days))
    if args.cmd == "train":
        policy = fit(list(store.training(args.repo)),seed=args.seed)
        policy["repo"] = args.repo
        with args.out.open("x") as out:
            json.dump(policy, out, indent=2)
        print(json.dumps(policy,indent=2))
    if args.cmd == "worker":
        if args.once:
            process(store)
        else:
            loop(store, threading.Event())
    if args.cmd == "serve":
        import uvicorn
        from .web import create_app
        token = os.getenv("CODERL_TOKEN")
        if not token:
            if args.host != "127.0.0.1" or os.getenv("CODERL_PUBLIC_URL"):
                raise ValueError("set CODERL_TOKEN for non-local use")
            token = secrets.token_urlsafe(36)
            print(f"Open http://127.0.0.1:{args.port}/#token={token} in your browser. Keep this local link private.", flush=True)
        app = create_app(store,token,not args.external_worker)
        if args.example:
            from .sources import fingerprint
            store.enqueue(LOCAL,"example","Refund policy · Order lookup",fingerprint(*example()),{})
        uvicorn.run(app,host=args.host,port=args.port,access_log=False,proxy_headers=False)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        sys.exit(main())
    except (OSError,ValueError) as e:
        print(str(e),file=sys.stderr)
        sys.exit(2)
