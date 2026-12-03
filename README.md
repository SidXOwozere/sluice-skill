![Sluice](docs/sluice-header.svg)

When you ask an agent to refactor a file, you may already have a history of changes that made it harder to maintain. The useful part is knowing which changes affected that file, what the measurements showed, and which diffs are worth reading before you make another change.

Sluice turns pinned Git history and frozen scanner exports into evidence an agent can look up while planning or reviewing a patch. The collector stores records in SQLite, and the MCP server serves a published index over stdio. Use the evidence to review the change and the re-check command to enforce the rules your project adopts.

## Get started

### Install the runtime and skills

Python 3.11+ and Git on macOS or Linux. On Windows, install and run inside Debian or Ubuntu on WSL 2; native Windows is untested.

Supported source languages are **Python, JavaScript, TypeScript, Java, and Go**.

```sh
uv sync --locked --extra sweep
uv run --locked --extra sweep python -m unittest discover -s tests -v
uv run --locked sluice --help
```

If your agent loads skills from a project directory, copy both [`sluice`](skills/sluice/) and [`sluice-evidence`](skills/sluice-evidence/) there. Keep the two directories together. Install the runtime separately so the scoring command and MCP server are available to your agent.

| Agent | Project skills folder | Setup guide |
| --- | --- | --- |
| Codex | `.agents/skills/` | [Codex CLI and desktop](docs/agents/codex.md) |
| Claude Code | `.claude/skills/` | [Claude Code](docs/agents/claude-code.md) |
| GitHub Copilot | `.github/skills/` | [Copilot in VS Code and the CLI](docs/agents/copilot.md) |

### Build an evidence index

1. Copy `repos.example.yaml` to `repos.yaml`. Set the local Git paths, refs, language suffixes, and capture directories. Set an immutable first-parent `start` SHA to bound large repositories. A shallow clone needs an explicit start and its first parent. Use `include` for source files or directory prefixes ending in `/`, and `exclude` for glob patterns. Keep one repository ID per history and policy configuration.
2. Create the capture directories. An empty directory is sufficient to collect Git-only hotspots.
3. Run the following commands from this directory.

```sh
mkdir -p .local/captures/example
uv run sluice collect --config repos.yaml --db .local/evidence.sqlite
uv run sluice export --db .local/evidence.sqlite > .local/records.jsonl
uv run sluice verify --export .local/records.jsonl
uv run sluice index --db .local/evidence.sqlite --index .local/index.json
```

Retain the reported export SHA-256 separately from the database. Supply it to `verify --sha256` to check the export against that reference. SQLite triggers protect records on the normal write path. An independently stored manifest is needed to detect tampering by someone with direct control of the database file.

The unchanged replay guarantee applies to the same local repository identity, policy, Git history, and capture files. The collector reports zero new records and zero new Git observations on that replay. It still checks capture contents against their saved digests. Use a new repository ID when replacing the history or policy for an existing one.

For Lizard, map repository-relative file suffixes to reader names in `languages`, for example `".java": java` and `".go": go`. A custom suffix such as `".gosrc": go` uses the configured reader while keeping the original file path in the capture. The existing `include` paths and `exclude` globs still set the scope. When expanding an existing language map, give the new scope a fresh repository ID and capture directory so it starts with a consistent set of measurements.

### Capture a completed SonarQube scan

Run this after trusted CI has finished a scan and while that revision is still the latest analysis of its project and branch. Set `SONAR_TOKEN` in the environment from a secret store. Supply an immutable configuration digest that covers analyzer and plugin versions, quality profiles and active rules, scanner flags, and analysis exclusions.

```sh
uv run sluice capture-sonar \
  --url https://sonar.example.org --project example \
  --revision "$CI_COMMIT_SHA" --config-sha256 "$SLUICE_SCAN_CONFIG_SHA" \
  --directory .local/captures/example
```

Add `--branch` when the server provides branch analysis and CI scans a named branch. The adapter expects the v1 project analyses, file complexity, and issue search response formats with `issueStatuses`. Compatibility with the target SonarQube version and profile is a deployment check. Existing scanners or CI jobs own scan execution. Serialize captures with the project's scan stream so the analysis stays current during extraction. HTTPS is the default. For a local trial, opt in to HTTP on a numeric loopback address with `--allow-loopback-http`. [SonarQube Web API](https://docs.sonarsource.com/sonarqube-server/extension-guide/web-api) · [SonarQube project history](https://docs.sonarsource.com/sonarqube-server/project-administration/maintaining-project/managing-project-history)

For Java and Go, Sonar captures from the matching quality profile supply findings and Sonar complexity observations just as they do for other languages. Use complete, revision-bound captures for both sides of a comparison. The re-check uses the findings from those captures and measures its own complexity with Lizard.

The collector also accepts existing observations in its frozen fixture format. Supply a UTF-8 JSON object per revision named `<full-commit-sha>.json`. Schema 1 requires `schema`, `revision`, `analysis`, `scanner`, `profile`, `complete: true`, and `files`. Each file key is a repository-relative path. Each file value contains integer `complexity`, a map `issues` from rule ID to active count, and a list `excluded_issues` of manually accepted, suppressed, or otherwise incomparable rules. The producer is responsible for coverage and commit binding. Keep the envelope limited to IDs and numeric observations.

## Ask your agent about a change

Give your agent the files you expect to touch and the behavior you want to preserve. For example:

> Use `sluice-evidence` to check the history of the files I want to refactor. Attach the bundle, read the cited diffs, and explain which past changes should inform this patch.

When you have a draft patch, ask the agent to use `sluice` to record its measured deltas and a verdict. The evidence bundle describes earlier changes. The verdict scores the current patch using its own measurements.

### Connect the evidence server

Configure your MCP host to launch the installed `sluice` executable with these arguments. Use an absolute path for the index.

```text
serve --index /absolute/path/to/.local/index.json --repo example
```

The local repo is bound at launch. Each optional `--allow-repo <id>` adds an explicitly authorized source of historical pairs. The process pins the index for its lifetime. A project outside the corpus can still retrieve examples from its explicit allowlist. Its local hotspot response has a null tip until the project is indexed. Launch a new process to pick up a newly published index. Keep the index file accessible only to trusted users or processes. Launch-time filtering applies to what MCP returns and does not replace file access controls.

- After identifying the task and likely files, call `retrieve_similar_follies` with `files` and `intent` before editing. The reply includes evidence IDs, the observed revisions, a short factual note, `metric_deltas`, and a file-scoped bundle ID. `metric_deltas.complexity` and `metric_deltas.hotspot` are signed differences from comparable observations. A null value indicates unavailable evidence. Sonar increases can appear with zero findings. If the project opts into observed repairs, send `include_observed_repairs: true` to also retrieve durable finding-count decreases whose introduction is outside the evidence window. These entries include before, after, and follow-up counts. Read the cited changes to see the repair. Share the same returned bundle with candidate reviewers.
- Call `local_hotspots` when the file scope changes. It reports the last observed churn × complexity signal for those files. Git estimates and scanner measures have different methods. Keep that distinction when comparing files.
- The default maximum is five examples. Callers can request up to eight. Match quality, deduplication, and the response budget can reduce the count. The internal canonical JSON budgets are 1,900 ASCII bytes for retrieval and 550 for local hotspots, counting each tool's text and structured results. Host framing and full prompt size are outside those budgets.

## Evidence policy

Sluice uses first-parent history and up to 20 available commits in the pinned window for hotspot churn. A pair requires adjacent comparable scans around the single-finding introduction and around its removal on the same preexisting path. The changes must touch the path, and the rule must stay absent through the configured follow-up. A correction must occur within 30 first-parent commits. The collector excludes ambiguous transitions, known source suppressions, moves to another file that raise the same finding there, and changed scanner profiles. This supports conservative file-and-rule attribution. Linked metric pairs also require a comparable complexity rise and a sustained return to baseline. The later diff must replace a code line introduced by the rise. Sluice records both metric directions and the cited revisions so reviewers can assess impact from the source.

The index ranks exact file matches first and then matches sparse vectors for issue terms and task topics. Task topics use paths and a bounded set of declaration names locked from cited diffs. A combined match ranks above a match on either channel alone. Stable record IDs break ties. Result rows report their match type.

These policies operate on the available first-parent history and comparable snapshots. The [pipeline fixtures](tests/test_pipeline.py) cover incomplete coverage, moves, suppressions, comparability, and sustained reductions. The [retrieval tests](tests/test_mcp.py) exercise ranking on bounded examples. A metric change or a high match is a prompt to inspect the cited diff. General retrieval quality and reviewer impact remain evaluation questions.

## Use with Neuromancer

Thanks to [@kiebor81](https://github.com/kiebor81) for [Neuromancer](https://github.com/kiebor81/neuromancer). Its approach to carrying project decisions and verification evidence across agent sessions inspired the Sluice evidence companion.

Use the [Sluice evidence companion](skills/sluice-evidence/SKILL.md) alongside Neuromancer planning, implementation and review. Bind the MCP process to the project and explicitly allowlist the reference repositories it may read. When the MCP returns `requires_bundle: true`, attach its bundle ID and covered file scope to the Neuromancer work item before proposing structural changes. Reviewers inspect the cited diff and use that same bundle to evaluate the candidate against the current contract and project checks. The flag covers all requested files even when the tool trims detailed rows.

## Check a candidate patch

The [`sluice` skill](skills/sluice/SKILL.md) guides the agent's review. If your project uses the verdict to block merges, require `sluice-recheck` as a protected CI check with bypass disabled. Run it from a trusted installation with trusted scanner and approval artifacts. Check the exact merge candidate whose first parent is the target base. Run the same command in a local `commit-msg` hook if you want feedback before committing.

```sh
# Local commit-msg hook. Capture revision = git write-tree from the active index.
uv run --locked --extra sweep sluice recheck --repo . --message-file "$1" \
  --sonar-base "$BASE_CAPTURE" --sonar-candidate "$STAGED_CAPTURE"

# Required CI check. Use the exact checked commit for the candidate capture.
uv run --locked --extra sweep sluice recheck --repo "$CANDIDATE_CHECKOUT" \
  --commit "$CANDIDATE_COMMIT" --sonar-base "$BASE_CAPTURE" --sonar-candidate "$COMMIT_CAPTURE"
```

The re-check reads Git blobs from the index or commit and uses the same threshold function as the skill. Its default language map covers Python, JavaScript, TypeScript, Java and Go. Pass `--config repos.yaml` in place of `--repo` to use a configured language map and file scope. Add `--repo-id` when the config lists multiple repositories.

The gate uses Lizard's maximum function complexity, that complexity times churn over up to 20 first-parent commits, and extra occurrences of normalized four-line blocks. It recognizes extraction through moved code and a new direct call. Use full Git history or provide the complete churn window and its parent. A hotspot rise requires complete Sonar captures with matching profiles for the exact base and candidate, even if both have zero findings. The local candidate capture must carry the staged tree ID as its revision. CI compares a commit and its first parent.

A negative score exits nonzero unless the final commit-message trailer block includes exactly one `Sluice-Override: <approval_reference>` and `--approval` supplies the matching record. Overrides require a trusted approval record containing `owner`, `reason`, timezone-qualified `expiry`, `base` (the base commit), and `candidate` (the candidate tree ID). The JSON also includes `approval_reference` and `triggers` (the exact file and rule entries from the failed check). See `sluice recheck --help` for the CLI option and the [recheck tests](tests/test_recheck.py) for the complete record format.

Keep the approval source and CI check definition outside candidate control. The fixture tests verify the command's JSON verdict and exit status. Hosted enforcement depends on the repository's protection settings and trusted inputs.

## Run an offline history sweep

Enable the optional Lizard analyzer and use a config with pinned revision windows and explicit source scope.

```sh
uv sync --locked --extra sweep
uv run --locked --extra sweep python -m sluice.lizard_scan --config repos.yaml --jobs 3
uv run --locked sluice collect --config repos.yaml --db .local/evidence.sqlite
```

The analyzer reads committed blobs and caches measurements by blob identity and language within each run. It writes frozen snapshots of functions above cyclomatic complexity 15, 60 non-comment lines, or six parameters. Its file complexity is the maximum measured function complexity. SonarQube uses its own analyzer and quality profile. Keep their counts and scores scoped to the corresponding profile. [Lizard analyzer](https://github.com/terryyin/lizard)

## Reviewer evaluation

The [paired replay guide](evals/README.md) covers GPT, Codex, and optional local Ollama review. The Sluice runtime is independent of the reviewer.

## What the tests cover

| If you want to check… | What the fixtures verify |
| --- | --- |
| Whether collection is repeatable | Collect, export, and verify produce byte-identical exports and zero new records on an unchanged replay. Non-fast-forward refs and incompatible policies leave existing records intact. [Collector CLI tests](tests/test_pipeline.py) |
| Whether saved evidence can change silently | Normal SQLite writes reject record mutation. Export verification detects a changed export against its saved digest. [Ledger tests](tests/test_pipeline.py) |
| Whether captures stay tied to a revision | Simulated Sonar responses cover revision binding, incomplete or changing responses, and refusal to overwrite a saved capture. [Sonar adapter tests](tests/test_sonar.py) |
| What an agent gets back from MCP | A real stdio call returns the expected locked `metric_deltas` and a well-formed `bundle_id`. The fixtures also cover scoping, unchanged index publishing, and response limits. [Locked fixture replay](tests/test_pilot_replay.py), [MCP tests](tests/test_mcp.py) |
| Whether an override is required | `sluice recheck` blocks a threshold-breaching change in Python, JavaScript, TypeScript, Java, or Go and accepts the same Git tree with a valid trailer and trusted approval. Other fixtures cover configured file scopes, the staged index, Sonar requirements, and extraction. [Re-check integration tests](tests/test_recheck.py) |
| What the Lizard sweep reads | Lizard measures committed blobs, including Java and Go and a configured custom suffix, and leaves matching captures alone on replay. [Lizard tests](tests/test_lizard_scan.py) |

Development used a frozen 20-repository pilot. This release includes selected locked fixtures and an exploratory reviewer harness. The automated checks establish behavior on those fixtures. Reviewer decision impact, live retrieval precision, and fleet throughput require separate evaluation.

## Out of scope

Additional scanners, large-scale historical mining, visual dashboards, and native Windows support are out of scope for this release.
