# Sluice

Sluice turns frozen scanner exports and local Git history into reproducible evidence that coding agents can use before editing. The collector runs locally with Git and SQLite. A separate command captures SonarQube results. The MCP server reads a published index over stdio.

## Install and verify

Use Python 3.11 or newer and Git on macOS or Linux.

```sh
uv sync --locked
uv run python -m unittest discover -s tests -v
uv run sluice --help
```

The suite creates disposable Git repositories and frozen scanner observations, and runs an actual MCP SDK client against the stdio server. It exercises the SonarQube response contract with fixtures.

## Collect evidence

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

Retain the reported export SHA-256 separately from the database. Supply it to `verify --sha256` to detect the deletion, addition, or modification of archived records. The export format is versioned compact JSON with sorted keys and ASCII escapes, ordered by record ID. SQLite stores the authoritative records. Immutable record triggers and appends through the collector protect the normal write path. The separate manifest is the integrity reference if someone can modify the database file directly.

The collector reports recent missing snapshots and caches Git observations per repository and revision. New captures fill coverage gaps without changing earlier locked records. The collector rejects overwritten captures, incompatible policy changes, and non-fast-forward history within an existing repository ID. Use a new ID for a replacement history or policy and choose which repository IDs the MCP process may read. An unchanged run inserts zero records and performs no per-commit Git analysis. An unchanged index publish preserves the existing index file. The collector reads capture files to confirm their contents even on unchanged runs.

### Capture a completed SonarQube scan

Run this after trusted CI has finished a scan and while that revision is still the latest analysis of its project and branch. Set `SONAR_TOKEN` in the environment from a secret store. Supply an immutable configuration digest that covers analyzer and plugin versions, quality profiles and active rules, scanner flags, and analysis exclusions.

```sh
uv run sluice capture-sonar \
  --url https://sonar.example.org --project example \
  --revision "$CI_COMMIT_SHA" --config-sha256 "$SLUICE_SCAN_CONFIG_SHA" \
  --directory .local/captures/example
```

Add `--branch` when the server provides branch analysis and CI scans a named branch. The adapter expects the v1 project analyses, file complexity, and issue search response formats with `issueStatuses`. Confirm these against the target server during onboarding. It uses HTTPS by default, rejects redirects, checks the revision and analysis before and after capture, and requires two matching reads of the normalized file evidence. It rejects incomplete pagination, including issue result sets that reach the 10,000-result cap. Serialize captures with the project's scan stream if the project advances too quickly during extraction. Existing installed scanners or CI jobs own scan execution and historical rescans. For a local trial, `--allow-loopback-http` permits the numeric loopback addresses `127.0.0.1` and `::1` with proxies disabled. [SonarQube Web API](https://docs.sonarsource.com/sonarqube-server/extension-guide/web-api) · [SonarQube project history](https://docs.sonarsource.com/sonarqube-server/project-administration/maintaining-project/managing-project-history)

An alternative scanner can write a frozen UTF-8 JSON object per revision named `<full-commit-sha>.json`. Schema 1 requires `schema`, `revision`, `analysis`, `scanner`, `profile`, `complete: true`, and `files`. Each file key is a repository-relative path. Each file value contains integer `complexity`, a map `issues` from rule ID to active count, and a list `excluded_issues` of manually accepted, suppressed, or otherwise incomparable rules. The producer is responsible for complete coverage and commit binding. Labels are short stable identifiers. Do not put credentials, raw source, or free-form scanner messages into the envelope.

## Use from an agent

Configure the MCP host to launch the installed `sluice` executable with these arguments. Use an absolute path for the index.

```text
serve --index /absolute/path/to/.local/index.json --repo example
```

The local repo is bound at launch. Each optional `--allow-repo <id>` adds an explicitly authorized source of historical pairs. The process pins the index for its lifetime. A project outside the corpus can still retrieve examples from its explicit allowlist. Its local hotspot response has a null tip until the project is indexed. Launch a new process to pick up a newly published index. Keep the index file accessible only to trusted users or processes. Launch-time filtering applies to what MCP returns and does not replace file access controls.

- After identifying the task and likely files, call `retrieve_similar_follies` with `files` and `intent` before editing. The reply includes evidence IDs, the observed revisions, a short factual note, `metric_deltas`, and a file-scoped bundle ID. `metric_deltas.complexity` and `metric_deltas.hotspot` are signed differences from comparable observations. A null value indicates unavailable evidence. Sonar increases can appear with zero findings. If the project opts into observed repairs, send `include_observed_repairs: true` to also retrieve durable finding-count decreases whose introduction is outside the evidence window. These entries include before, after, and follow-up counts. Read the cited changes to see the repair. Share the same returned bundle with candidate reviewers.
- Call `local_hotspots` when the file scope changes. It reports the last observed churn × complexity signal for those files. Git estimates and scanner measures have different methods. Keep that distinction when comparing files.
- The default maximum is five examples. Callers can request up to eight. Match quality, deduplication, and the context budget can reduce the count. The planning tool packs relevant examples first and keeps the attachment flag for every requested file. The two tool results cap their combined canonical JSON at 2,450 ASCII bytes, counting both the text summary and structured data. This is a conservative bound for byte-level BPE tokenizers and leaves room for client framing under the proposed 2,500-token budget. Hosts that add substantial context should count their complete prompt.

## Evidence policy

Sluice uses first-parent history and up to 20 available commits in the pinned window for hotspot churn. A pair requires adjacent comparable scans around the single-finding introduction and around its removal on the same preexisting path. The changes must touch the path, and the rule must stay absent through the configured follow-up. A correction must occur within 30 first-parent commits. The collector excludes ambiguous transitions, known source suppressions, moves to another file that raise the same finding there, and changed scanner profiles. This supports conservative file-and-rule attribution. Linked metric pairs also require a comparable complexity rise and a sustained return to baseline. The later diff must replace a code line introduced by the rise. Sluice records both metric directions and the cited revisions so reviewers can assess impact from the source.

The index ranks exact file matches first and then matches sparse vectors for issue terms and task topics. Task topics use paths and a bounded set of declaration names locked from cited diffs. A combined match ranks above a match on either channel alone. Stable record IDs break ties. Result rows report their match type.

Candidate quality stays advisory. The metric and the retrieval rank are evidence pointers for the agent and reviewer. Retrieval quality depends on useful examples in the authorized corpus.

## Use with Neuromancer

Use the [Sluice evidence companion](skills/sluice-evidence/SKILL.md) alongside Neuromancer planning, implementation and review. Bind the MCP process to the project and explicitly allowlist the reference repositories it may read. When the MCP returns `requires_bundle: true`, attach its bundle ID and covered file scope to the Neuromancer work item before proposing structural changes. Reviewers inspect the cited diff and use that same bundle to evaluate the candidate against the current contract and project checks. The flag covers all requested files even when the tool trims detailed rows.

## Enforce the structural change gate

The [`sluice` skill](skills/sluice/SKILL.md) is advisory inside the agent. Require `sluice-recheck` as a protected CI check with bypass disabled for the protected branch. Run the command from a trusted Sluice installation, with trusted scanner and approval artifacts, against the exact merge candidate whose first parent is the target base. A local `commit-msg` hook can run the same check for feedback before committing.

```sh
# Local commit-msg hook. Capture revision = git write-tree from the active index.
uv run --locked --extra sweep python -m sluice.recheck --repo . --message-file "$1" \
  --sonar-base "$BASE_CAPTURE" --sonar-candidate "$STAGED_CAPTURE"

# Required CI check. Use the exact checked commit for the candidate capture.
uv run --locked --extra sweep python -m sluice.recheck --repo "$CANDIDATE_CHECKOUT" \
  --commit "$CANDIDATE_COMMIT" --sonar-base "$BASE_CAPTURE" --sonar-candidate "$COMMIT_CAPTURE"
```

The re-check reads Git blobs from the index or commit and uses the same threshold function as the skill. It measures Python, JavaScript and TypeScript with Lizard maximum function complexity, that complexity times churn over up to 20 first-parent commits, and extra occurrences of normalized four-line blocks. It recognizes extraction through moved code and a new direct call. Use full Git history or provide the complete churn window and its parent. A hotspot rise requires complete Sonar captures with matching profiles for the exact base and candidate, even if both have zero findings. The local candidate capture must carry the staged tree ID as its revision. CI compares a commit and its first parent.

A negative score exits nonzero unless the final commit-message trailer block includes exactly one `Sluice-Override: <approval_reference>` and `--approval` supplies the corresponding trusted owner record. That JSON record contains `owner`, `reason`, `approval_reference`, timezone-qualified `expiry`, `base` (the base commit), `candidate` (the candidate tree ID), and `triggers` (the exact file and rule entries from the failed check). Keep the approval source and CI check definition outside candidate control. The command prints its own JSON verdict for CI.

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

## Live pilot acceptance

Start with 10–20 authorized repositories across the three target languages. Record the corpus and configuration digests, scan coverage, and linkage yield. Review held-out tasks for transferable matches and score precision@5 against an independently labelled set, using 0.70 as the proposed threshold. Report abstentions separately. Run paired agent tasks with and without evidence, freeze the corpus before each task cutoff, and use blinded debt review and functional correctness as outcomes. Track hotspot-risk changes as a secondary measure. Include examples that pass tests while preserving structural debt.

Record first-pass wall time, scanner queue time, compute, storage, and per-repo setup effort. Measure an unchanged run and a single-repo update before estimating fleet cost. The live SonarQube version, repositories, language profiles, and scan capacity are needed to run this evaluation. The fixture suite establishes behavior under controlled inputs. Live retrieval quality and 200-repository throughput need measured results.
