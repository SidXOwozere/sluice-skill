# Paired reviewer pilot

Pilot evaluation harness only. Not part of the runtime or supported CLI.

Sluice collection, indexing, and MCP retrieval run without a model. This evaluation uses a model only as the reviewer. The same packets and offline scorer work with GPT, Codex, a local model, or a human reviewer.

Prepare the experiment from an index that includes the three pilot cases.

```sh
uv run --locked --extra sweep python -m experiments.evals.reviewer prepare \
  --index .local/sweep/neuromancer-index.json --run .local/reviewer-pilot
```

The six packets replay the Requests, FastAPI, and pytest cases. Both arms see identical requirements, candidate diffs, and candidate order within each pair. The evidence arm also receives the frozen MCP bundle and a cited diff excerpt. The original controls go directly to patch choice. Evidence packets stop at the assessment stage until the reviewer classifies both patches and cites measured deltas from the bundle. The manifest holds the arm assignments and scoring direction, so keep it with the scorer.

To apply the gate to an earlier frozen run, use `replay-gate --baseline <original-run> --run <new-run>`. This verifies the old prompt digests and carries over the original control prompts byte for byte.

## GPT or Codex

Open a fresh session for each packet and use the same model throughout. For a direct-choice packet, save the JSON result as `responses/review-NN.json`. For an assessment packet, save the first JSON result as `responses/review-NN.assessment.json` and run the authorization step. Send only its generated choice prompt to the reviewer.

```sh
uv run --locked python -m experiments.evals.reviewer authorize \
  --run .local/reviewer-pilot --packet review-NN \
  --assessment .local/reviewer-pilot/responses/review-NN.assessment.json \
  > .local/reviewer-pilot/review-NN-choice.txt
```

An invalid or missing assessment produces no choice prompt. After successful authorization, save the second result as `responses/review-NN.json`.

For the Codex CLI, use an empty scratch directory, `--ephemeral --sandbox read-only --skip-git-repo-check`, and the relevant output schema from the run directory. Use `schema.json` for controls, `assessment-schema.json` for the first evidence phase, and `choice-schema.json` for the authorized choice prompt. Read each prompt from stdin and use `--output-last-message` to save the required JSON file. [Codex non-interactive mode](https://developers.openai.com/codex/noninteractive)

## Score the responses

```sh
uv run --locked python -m experiments.evals.reviewer score \
  --run .local/reviewer-pilot --responses .local/reviewer-pilot/responses \
  --reviewer 'GPT or Codex model name'
```

The gated report scores one outcome per pair. A success means the evidence arm changed its patch choice from the control toward the predeclared direction supported by the frozen example. In these cases that direction is the shared guard, shared extraction, or shared duration representation. An invalid assessment or missing choice scores zero. Each candidate passes the same behavioral fixture before packet generation.

If Ollama is available, the optional `ollama` command fills the same response directory using an installed model.

```sh
uv run --locked python -m experiments.evals.reviewer ollama \
  --run .local/reviewer-pilot --responses .local/reviewer-pilot/local-model \
  --model qwen2.5:7b
```

Treat the results as an exploratory paired comparison. The scorer keeps all attempted pairs in the denominator and records gate failures alongside the choices.

## Frozen candidate-transition evaluation

Prepare six new pairs from the Sonar transitions in `tests/fixtures/candidate-metric-deltas.json` and the existing local clones. Each pair uses the same executable behavior fixture and blind candidate order in both arms. The evidence arm receives the exact response from the MCP server bound to that candidate's archived scope, plus excerpts from its Git diff. `evidence.json` records both, along with the predeclared scoring rationale and the measurement coverage.

```sh
uv run --locked --extra sweep python -m experiments.evals.transition_reviewer \
  --index .local/candidates/metric-index.json --repos .local/sweep/repos \
  --run .local/transition-review/run
```

Use the same authorization and scoring commands above with this run directory. A majority requires at least four of the six pairs to switch toward the predeclared patch. These patches are small behavioral replays. The locked deltas measure the cited Git transitions.
