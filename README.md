<div align="center">

<img src="coderl/static/mark.svg" alt="" width="64">

# CodeRL++

**Find the input that changed. Reproduce it. Review the fix.**

[![Service CI](https://github.com/Sap1x/CodeRL-/actions/workflows/review.yml/badge.svg?branch=feat%2Fcoderl-review-platform)](https://github.com/Sap1x/CodeRL-/actions/workflows/review.yml)
![Python 3.11 and 3.12](https://img.shields.io/badge/Python-3.11%20%7C%203.12-2456df)
![Review mode](https://img.shields.io/badge/Merge%20control-human-007456)

[Quick start](#quick-start) · [Pull request automation](#pull-request-automation) · [Runbook](docs/OPERATIONS.md) · [Research](docs/RESEARCH.md)

</div>

What happens when `days <= 30` becomes `days < 30`? On a ₹1,000 order, a customer requesting a refund on day 30 receives ₹500. A second edit mistakes an order ID for a list index. Correcting the first line leaves the second defect in place.

CodeRL++ takes a Python change, compares specific inputs against the original implementation or explicit expectations, and exports reproducible tests. When a small correction restores all compared outcomes, a developer can inspect the diff and run it against the full suite.

![CodeRL++ inbox showing separate refund and order lookup failures](assets/review-inbox.png)

## Quick start

Run from the checkout root with Python 3.11 or 3.12 and Git. The first review works offline after installing dependencies. No model account, database server or GitHub credentials are required.

```bash
git clone --branch feat/coderl-review-platform https://github.com/Sap1x/CodeRL-.git
cd CodeRL-
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-review.txt
python -m coderl serve --example
```

Open the **private link printed in your terminal**. Select **Checks** to compare inputs, **Patch** to download a change and **Tests** to download executable regression tests. **New review** accepts your own Python code or a built-in shipping example. **Accept** and **Reject** save feedback. Only a developer can change the checkout or merge a pull request.

<details>
<summary>See the check-by-check comparison</summary>

![Refund cases with expected, changed and candidate values](assets/review-checks.png)

</details>

### Review a real repository

Use another terminal in this checkout with the same virtual environment. The CLI compares committed files from the Git merge base to the proposed head. Uncommitted work is excluded.

```bash
python -m coderl review --repo ../your-project --base main --head HEAD \
  --out review-output --store
```

Use a fresh output directory for every export. It contains `report.json`, `candidate.patch` and a standalone `test_coderl_XX.py` for each file with cases. The patch is empty when the repair criteria are unmet. Check a downloaded patch from the target project's root with `git apply --check /path/to/candidate.patch`. Read generated tests and run them only in an appropriate isolated environment.

| Use case | Command |
|---|---|
| Reproduce the bundled example | `python -m coderl demo --json` |
| Gate a trusted business rule | `python -m coderl review --base main --fail-on contract` |
| Compare full suites in isolated containers | `python -m coderl review --base main --suite-image my-project-tests:local` |
| Group a local build log | `python -m coderl triage build.log` |
| Run a separate queue worker | `python -m coderl worker` |
| Train a priority policy on recorded decisions | `python -m coderl train --repo local:workspace --out policy.json` |

## Pull request automation

**GitHub Actions** is the simplest route. Copy [the replay workflow](.github/workflows/replay.yml) into the target repository's `.github/workflows/` directory. It uses a pinned action, read-only checkout and the Python standard library. The job annotates findings and publishes a summary, without importing the proposed files or sending code to a model. It defaults to advisory mode. Even without a comparable base, static checks cover shared mutable defaults, repeated keys, unreachable code, tuple conditions, identity comparisons and returns in finally blocks. The pinned action revision is independent of this branch, so update it deliberately when upgrading.

**GitHub App** adds an inbox, optional GitHub login, CI failure triage, repository-scoped history and optional neutral check runs. See [deployment and permissions](docs/OPERATIONS.md#connect-github). The GitHub App needs separate registration and an HTTPS host.

### Define expected behaviour

Commit a `.coderl.json` array on the base branch. A pull request cannot modify its own expectations for that review. For example, free shipping starts at 500.

```json
[
  {
    "file": "pricing.py",
    "function": "shipping",
    "args": {"total": 500},
    "expected": 0
  }
]
```

See the [method and state example](examples/refunds/base/.coderl.json). With no contract, CodeRL++ samples numerical boundaries and control values. It identifies changes in behaviour and asks the developer to judge intent. A failing baseline is excluded from attribution.

## How a review works

```mermaid
flowchart TD
    G[Git commits or pull request] --> D[Compare Python functions]
    D --> C[Base contracts and boundary inputs]
    D --> M[Optional model probes]
    M --> C
    C --> R[Replay base and head]
    R --> B{Changed outcome?}
    B -->|Yes| P[Try narrow line edits]
    P --> T{All cases pass?}
    T -->|Yes| V[Offer patch and tests]
    T -->|No| F[Report unresolved cases]
    B -->|No| S[Report coverage and skips]
    V --> H[Developer decision]
    F --> H
    H --> L[Repository feedback]
    L --> Q[Optional offline priority training]
```

| Component | Implementation |
|---|---|
| Review engine | Python AST, bounded interpreter, explicit contracts, generated `unittest` cases |
| Repair | Comparison, arithmetic, numeric and ID lookup edits with removal of unnecessary changes |
| Verification | Limited evaluation in the service, opt-in Docker execution for project and generated tests |
| Service | FastAPI, SQLite WAL or PostgreSQL, leased jobs, deduplicated events and signed sessions |
| Learning | Repository feedback, optional context retrieval, model input proposals and offline priority training |

## Evidence and limits

The bundled [refund fixture](examples/refunds) isolates one method from the original `medium_001` task. These are the outcomes for that fixture only.

| Revision | Generated tests | Independent project test |
|---|---|---|
| Base | 6 passed | Passed |
| Changed | 4 passed, 1 failure, 1 error | Failed |
| Candidate | 6 passed | Passed |

[CI run with container and PostgreSQL checks](https://github.com/Sap1x/CodeRL-/actions/runs/51993244797) · [Browser acceptance test](tests/browser_smoke.py) · [Docker and database validation](tests/deployment_smoke.py)

The hosted review path evaluates a **bounded subset of Python**. It skips unsupported calls and complex application behaviour. A passing replay does not establish full application correctness. New code, framework integrations, concurrency and external services need their own project tests.

The [original OpenEnv project](docs/RESEARCH.md) remains available. The optional learning component in this release prioritises findings. Earlier training projections are separate from measured review results.

## Contributing

```bash
python -m unittest discover -s tests -v
python test_validation.py
```

Use a focused fixture covering a base case, a change and a clean control. Include the supported Python subset, any new data sent outside the process and the expected failure behaviour in your pull request.
