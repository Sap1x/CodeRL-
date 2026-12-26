# Research, feedback and evaluation

## Original OpenEnv environment

The project began as a staged code-review environment for the Meta OpenEnv hackathon. The original [submission and links](https://github.com/Sap1x/CodeRL-/blob/cbf4a4f864eb7f45cddd8a6190ddec0bd2161321/README.md) are preserved in Git history. [Environment](../env/environment.py), [reward](../env/reward.py), [memory](../env/memory.py), [curriculum](../env/curriculum.py), [grader](../env/grader.py) and [notebook](../notebooks/train_coderl.ipynb) remain available.

Use an isolated research environment with the original dependencies.

```bash
python -m pip install -r requirements.txt
python test_validation.py
uvicorn server:app --host 127.0.0.1 --port 7860
```

Run one local experiment at a time. The original research server shares a single environment. Do not expose that server as the multi-user review API. Its six tasks have labels for deterministic grading and curriculum feedback. In this release, the coverage tool reports missing measurements explicitly. It no longer uses expected issue lines as a substitute for execution coverage. Observation and inference now carry the tool outputs and cross-episode memory summary.

The checked-in notebook compares a random baseline and a heuristic agent. The historical Colab demonstration includes a projected training score. These do not provide sufficient evidence for a trained language model performance claim. Previous training graphs and project descriptions are historical material. No full-model recall, latency, false-positive reduction or deployment-scale claims are made for this release.

## Optional language model

The review engine works without a network call. Enable a compatible Chat Completions endpoint only for code you may share with it. For the CLI, set `CODERL_MODEL_URL` to the full HTTPS endpoint, `CODERL_MODEL` to the model name and optionally `CODERL_MODEL_KEY`. Use `--model` on a review. For background jobs, also set `CODERL_MODEL_REPOS` to a comma-separated list of opted-in repository names. Local examples and manually pasted code use `local:workspace`.

The advisor gets the path, up to 12,000 diff characters, up to three paragraphs retrieved by token overlap from the base revision's `.coderl/context.md`, and up to six matching rule/decision pairs. Avoid confidential text in these files and diffs. Feedback notes and contract expectations are not sent as separate fields. The model can propose JSON inputs and line observations. The evaluator derives reference values. Invalid responses fall back to deterministic review. Model notes are labelled advisory and excluded from GitHub annotations.

## Offline priority training

The trainable component is a small binary policy for deciding which findings to show first. It uses an eight-action group per sample, within-group advantage normalisation, a clipped probability ratio and a KL penalty against the initial uniform policy. Agreement with the recorded accept/reject decision receives +1, disagreement −1. Policy output changes ordering within each file. It cannot suppress a contract failure, change expectations or merge a patch.

1. Record real accept and reject decisions in the dashboard. Only the latest decision per finding is used. An audit history records changes.
2. Select the exact repository identifier from the dashboard. Keep data from different workspaces separate.
3. Run `python -m coderl train --repo owner/project --seed 17 --out policy.json` in a private directory. Use at least ten decisions across five revisions, including both outcomes. This is a minimum for running the trainer, not a statistical adequacy threshold.
4. Inspect the seed, optimisation steps, partition sizes, held-out decision accuracy and majority baseline. The trainer keeps whole revisions together. Small samples, duplicate patches across revisions and selective feedback can bias evaluation. Compare against a chronological holdout before rollout.
5. Set `CODERL_POLICY` to a reviewed model path on the worker, then restart it. Each artifact is restricted to its repository. Unset the variable to restore default ordering. Never publish private policy artifacts without review.

The tests train on synthetic feedback solely to check determinism and isolation. They do not establish quality on application code. The deployment does not fine-tune an LLM.

## Evaluation protocol

- Freeze a corpus of independent changes including clean refactors, intentional specification changes, real defects and examples outside the supported evaluator. Deduplicate by patch family and keep related revisions together.
- Label defects without showing annotators the model output. Keep final labels and tests out of prompts, retrieval and policy training. Record unresolved or ambiguous reports separately.
- Compare the deterministic baseline, model probes and ranking policy on the same held-out revisions. Record tool versions, test image digests, timeouts, model configuration, seed, costs and revision IDs.
- Report finding precision and recall against independent labels. Publish eligible file coverage and skip counts alongside them. Track patch success only when independent tests pass and previously passing tests remain green. Report human acceptance separately.
- Measure wall-clock queue delay and end-to-end review latency independently from analysis time. Report p50 and p95 by patch size. Before shared use, test worker loss, rate limits, duplicated events, stale commits, backups and access revocation.

## Verification commands

```bash
python -m unittest discover -s tests -v
python test_validation.py
python -m pip install 'playwright>=1.53,<2'
python -m playwright install chromium
python -m tests.browser_smoke
```

For the Docker and PostgreSQL integration check, use a disposable CI host with Docker. The test starts a temporary PostgreSQL container and removes it on exit.

```bash
python -m pip install 'psycopg[binary]>=3.2,<4'
docker build -f tests/Dockerfile.suite -t coderl-suite:ci tests
python -m tests.deployment_smoke
```
