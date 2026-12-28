"""Secretless GitHub Action. Load only the pinned action and the standard library."""
import json
import os
from pathlib import Path
import re
import sys
from tempfile import mkdtemp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from coderl.engine import review
from coderl.sources import git_changes


def main():
    base, head = (os.environ["REVIEW_"+k] for k in ("BASE","HEAD"))
    if not all(re.fullmatch(r"[a-f0-9]{40}", v) for v in (base,head)):
        raise SystemExit("Pass the full base and head commit hashes")
    changes, contracts, notes, merge, revision = git_changes(Path(os.environ["GITHUB_WORKSPACE"]),base,head)
    report = review(changes,contracts,limitations=notes)
    report.update(base=merge,head=revision)
    outdir = Path(mkdtemp(prefix="coderl-",dir=os.environ["RUNNER_TEMP"]))
    path = outdir/"report.json"
    path.write_text(json.dumps(report, indent=2)+"\n")
    count = sum(len(f["limitations"]) for f in report["files"])+len(report["limitations"])
    lines = ["## CodeRL++ · "+report["status"], "",
             f"Compared {len(changes)} Python files against the common ancestor of this pull request.",
             "", f"Static checks ran on {report['static_files']} files and found {report['counts']['static']} new diagnostics.",
             "", f"**{report['passed']} passed · {report['failed']} changed · {report['skipped']} skipped**",
             "", f"Scope limits reported · {count}", "",
             "A behaviour difference can be intentional. This bounded replay complements project tests.", ""]
    if not report["total"]:
        lines.extend(["No behavioural comparison ran. Check scope and run the project's tests.", ""])
    shown = 0
    for file in report["files"]:
        for finding in file["findings"]:
            if shown == 30:
                break
            # Rules and kinds are fixed labels. No untrusted source text in workflow commands.
            name = finding["rule"]
            level = "warning" if finding["kind"] in ("contract","syntax") else "notice"
            number = finding["line"]
            print(f"::{level} file={file['path']},line={number},title=CodeRL++::{name}")
            lines.append(f"- {finding['kind']} · {name} at "+chr(96)+file["path"]+"#"+str(number)+chr(96))
            shown += 1
    if shown == 30:
        lines.append("Showing the first 30 findings.")
    with open(os.environ["GITHUB_STEP_SUMMARY"],"a",encoding="utf-8") as stream:
        stream.write("\n".join(lines)+"\n")
    with open(os.environ["GITHUB_OUTPUT"],"a",encoding="utf-8") as stream:
        stream.write(f"report={path}\nstatus={report['status']}\n")
    return int(os.getenv("REVIEW_ENFORCE")=="true" and report["status"]=="attention")


if __name__=="__main__":
    sys.exit(main())
