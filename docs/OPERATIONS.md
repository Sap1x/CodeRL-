# Operate CodeRL++

## Choose an operating mode

| Mode | Data location | Who can see the results |
|---|---|---|
| `python -m coderl review` | Terminal and optional local export | Local operator |
| [Read-only action](../.github/workflows/replay.yml) | Temporary runner report, annotations and job summary | People with Actions access |
| `python -m coderl serve` | SQLite by default | Local operator using the private terminal link |
| GitHub App | Service database and optional neutral check | Operator and signed-in writers on enabled repositories |

The service never commits changes, pushes suggestions, modifies tickets or approves pull requests. Developer decisions are stored for prioritisation. Where a report says “passed”, it refers to the displayed inputs and execution mode.

## Start locally

Install `requirements-review.txt`, then run `python -m coderl serve --example`. The server binds to `127.0.0.1:8777` and generates a new private link each time unless `CODERL_TOKEN` is configured. Sessions expire after 30 minutes. An operator token grants access to every workspace on the instance. Keep it out of source, terminal captures and access logs.

For Docker Compose, generate a private configuration once from the project root.

```bash
umask 077
test -e .env || python3 -c 'from pathlib import Path; import secrets; print(Path(".env.example").read_text().replace("CODERL_TOKEN=", "CODERL_TOKEN="+secrets.token_urlsafe(48)))' > .env
docker compose -f compose.review.yaml up -d --build
docker compose -f compose.review.yaml ps
```

Visit http://127.0.0.1:8777 and enter `CODERL_TOKEN` from your private `.env`. Select **New review → Run refund example**. The API and worker share a local volume. The service runs without root privileges or a mounted container socket. Stop with `docker compose -f compose.review.yaml down`. Keep the state volume for restart recovery.

For a plain Python service, export the variables in your process environment. The CLI does not automatically parse `.env`. Start `python -m coderl serve --external-worker` and `python -m coderl worker` as separate supervised processes using the same database.

## Connect GitHub

1. Deploy behind an HTTPS reverse proxy. Restrict upstream access to the proxy, preserve the public Host header, limit payloads, rate-limit authentication and webhooks and keep query strings out of logs. Set `CODERL_PUBLIC_URL` to the HTTPS origin without a path. Use different random secrets for `CODERL_TOKEN` and `GITHUB_WEBHOOK_SECRET`. Each must be at least 32 characters.
2. Register a [GitHub App](https://github.com/settings/apps/new) with the webhook endpoint `/api/github/events` and your webhook secret. Subscribe to **Pull request**. Add **Workflow run** to inspect CI failures. Start with just the repositories where reviewers have consented to automated analysis.
3. Give the app **read** access to Contents and Pull requests. Add Actions read access for CI diagnosis. Grant Checks read and write only when publishing check runs. Do not grant Contents write access. Repository metadata access is supplied by GitHub.
4. Set `GITHUB_APP_ID` to the numeric app ID. Generate the app private key. For Python, set `GITHUB_PRIVATE_KEY_FILE` to the protected PEM path. For Compose, set `CODERL_KEY_PATH` to its absolute host path. Make it readable by only the service worker identity (container UID 10001). Never place it under version control.
5. Install the app on selected repositories. Set `CODERL_REPOS` to their comma-separated names, e.g. `owner/shop,owner/billing`. With Compose run `docker compose -f compose.review.yaml -f compose.github.yaml up -d --build`. Keep `CODERL_PUBLISH_CHECKS=0` during rollout. Set it to `1` and restart to enable neutral check runs with up to 50 annotations.
6. To allow team sign-in, configure the callback URL `/auth/callback` on the same HTTPS origin and set `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET`. The service uses state and PKCE. At login, it intersects the app allowlist with repositories for which GitHub reports push permission. Sessions retain that snapshot until expiry. Removing a repository from the allowlist and restarting takes it out of scope. Rotate the operator token and restart all API processes to revoke every session.
7. Verify the webhook ping and open a non-draft test PR. Confirm a single entry for the head SHA. Redeliver the same event to verify deduplication. Push another commit and confirm stale work cannot post to the current revision. A new event for the same PR, base and head intentionally reuses the existing review.

GitHub documentation covers [webhook signatures](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries), [installation tokens](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app) and [check runs](https://docs.github.com/en/rest/checks/runs). This integration uses API version `2026-03-10`. Protect the application hostname and review app access periodically. Repository identity is based on the allowlisted name. Before transferring or reusing a repository name, remove it from the allowlist and isolate or retire the previous database records.

### Data and access boundaries

- The automatic path reads files at the merge base and the proposed commit. It compares up to 32 Python files in the first 100 changed paths, each up to 96,000 bytes. Removed, unsupported and oversized inputs can produce scope limitations. Cross-fork file access depends on the app installation.
- Base `.coderl.json` must be a valid JSON array with up to 64 cases and fit 65,536 bytes. Each case contains `file`, `function`, `args` and `expected`. An optional `state` dictionary supplies plain instance fields for a single class method. Do not include personal or confidential inputs.
- The evaluator supports selected arithmetic, comparisons, conditions, assignments, JSON container access, simple `len` and single-generator `next` lookups. It has an expression budget. No repository module is imported by the API or its review worker. Decorators, arbitrary function calls, loops, asynchronous methods and unsupported states can return an inconclusive result. The interpreter cannot model arbitrary Python semantics or side effects.
- Baseline contracts, test inputs, changed lines in findings, patches, feedback, titles, test code and model notes can be retained. Queued manual comparisons temporarily contain the submitted source. Terminal jobs discard that payload. No live model integration is enabled by default.
- CI triage examines up to ten failed jobs from the first hundred. It limits log reads, filters diagnostic signatures and retains categories and fingerprints. It does not store raw logs. Job and step names can still contain sensitive information. Missing logs or an unsupported download host produce a step-only report.
- Signatures are grouped hints. Confirm root cause and flakiness with reruns. No ticketing or messaging system is contacted.
- Treat every generated test, patch and model note as untrusted. Review all changes and use an isolated test environment before adopting a patch.

## Isolated execution

The CLI's `--suite-image` option runs real tests on the base, head and, if available, candidate. Use a dedicated ephemeral runner. Keep the Docker daemon and credentials away from the HTTP service. Container restrictions reduce risk, but hostile workloads warrant a separate VM or other stronger isolation.

Prebuild an image containing `/bin/sh`, `tar`, Python, pytest and the target's pinned dependencies. The bundled [test image](../tests/Dockerfile.suite) is suitable for the included fixture. Select trusted images, pin their digests in your infrastructure and keep them current.

```bash
docker build -f tests/Dockerfile.suite -t coderl-suite:ci tests
python -m coderl review --repo ../your-project --base main --head HEAD \
  --suite-image coderl-suite:ci --out review-output
```

Each run uses a fresh snapshot from regular Git blobs without submodules, symlinks, local edits or Git metadata. The runner caps snapshots at 5,000 files and 48 MB. It streams a tar archive into a temporary filesystem, drops capabilities, disables networking and runs as a non-root user with CPU, memory, process and time limits. Projects that require network access, service dependencies, package installation during tests, exact filesystem metadata or nonstandard imports may need their own separate CI verification. Results reflect process exit codes. A failing executable suite always returns a nonzero CLI status, including an intentionally broken head. The bounded candidate remains a proposal even if the suite fails. Review the `suite` field before acting.

### CLI gates

| Flag | Behaviour |
|---|---|
| `--fail-on never` | Advisory replay by default |
| `--fail-on contract` | Exit 1 for syntax errors and base-validated contract failures |
| `--fail-on difference` | Also exit 1 for observed result changes |
| `--fail-on incomplete` | Also require a clear result and replayable cases |

Operational or argument errors return nonzero. The action only enables the contract gate when `enforce-contracts` is set to `true`. Start advisory and audit results before requiring it for merges.

## Database and reliability

SQLite in WAL mode is intended for one host. For multiple worker hosts install `psycopg[binary]>=3.2,<4` and set `CODERL_DB` to a TLS-protected PostgreSQL DSN. The Docker image includes this driver. The application creates its tables on startup. Use an application-specific database and role. Keep database backups and secrets outside the checkout.

Workers claim a durable lease for 20 minutes. PostgreSQL uses row locking with `SKIP LOCKED`. Only the owner of the current lease can record completion. Transient GitHub failures retry with backoff up to three attempts. Jobs can be redelivered after a worker crash. An external write cannot be transactional with the database, so published checks are reconciled by external review ID. Monitor duplicate side effects after timeouts.

| Endpoint | Purpose |
|---|---|
| `GET /healthz` | Process health and release version |
| `GET /readyz` | Database connectivity |
| `GET /metrics` | Authenticated Prometheus-style counts for the latest 100 visible jobs |
| `GET /api/reviews` | Latest visible summaries |
| `GET /api/reviews/{id}` | Full report and current decisions |
| `POST /api/reviews` | Operator-only JSON using `path`, `base`, `head` and optional `contracts` |
| `POST /api/reviews/{id}/feedback/{finding_id}` | Record `decision` of `accepted` or `rejected` and optional `note` |

Use the operator bearer token only over HTTPS or loopback. The dashboard uses HTTP-only cookies and a required custom header on mutating requests. Reverse proxies must not add permissive cross-origin access.

Monitor failed jobs, oldest queued work, worker exits, rate limits, disk and database usage. Configure infrastructure alerts separately. `python -m coderl prune --days 30` permanently removes terminal jobs older than 30 days and their associated decisions and audit history. Choose a retention policy before scheduling it. Stop writers before a coordinated backup, test restoration on separate infrastructure, and deploy only after a private staging review.
