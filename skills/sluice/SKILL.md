---
name: sluice
description: Use before accepting, approving, or emitting any structural patch, including refactors and changes to control flow, module boundaries, or shared helpers. Score measured deltas and require a verdict before release.
---

# Sluice scoring gate

Apply this advisory gate inside the agent workflow before approving, applying, or emitting the exact candidate diff. Measure a draft in isolation when needed. Use this gate alongside project verification and the [Sluice historical evidence skill](../sluice-evidence/SKILL.md).

## Collect evidence

- Measure each touched source file at the base and candidate using the same project tools, versions, and settings. Record signed candidate-minus-base deltas for complexity, churn-weighted hotspot risk, and duplication. Cite the measurement artifact and identify the exact base and candidate. Keep the duplication unit fixed. For hotspots, use churn × complexity over up to 20 first-parent commits, counting the candidate as the next change. High churn means the upper quartile of files with nonzero churn in the base window, including cutoff ties.
- For projects using `python -m sluice.recheck`, use its measurements for the agent verdict. It uses Lizard maximum function complexity, that complexity multiplied by churn, and extra occurrences of normalized four-line blocks. Comparable Sonar captures supply the findings.
- When Sluice MCP is available, call `retrieve_similar_follies` with the touched files and task intent. Save the actual request `arguments` and returned `structuredContent` together in `bundle.json`. Cite the returned `bundle_id` and request file scope, even when no examples match. If the tool is unavailable, record the reason. A project-required bundle that cannot be obtained blocks release. Historical deltas support review. Measure the candidate itself for scoring.
- Inspect the diff for actual extraction of existing logic. Use an `extraction` object with `moved_code` and the repository-relative `destination`, or null. When hotspot risk rises, set `sonar_findings_unchanged` from comparable current Sonar findings. Use true for two zero observations or unchanged findings by rule, and false for changed findings.

## Score and decide

Score **negative** if any touched file meets any of these thresholds:

- `complexity_without_extraction` applies when complexity rises by **more than 3** without a verified extraction of logic from that file.
- `hotspot_sonar_unchanged` applies when hotspot risk rises and Sonar maintainability findings are zero on both sides or unchanged by rule.
- `duplication_high_churn` applies when duplication increases in a file that was already high-churn at the base.

Otherwise score **positive** if at least one measured delta decreases and none increase. Score **neutral** in all other cases that have complete evidence. Apply the thresholds per file so a reduction elsewhere cannot offset a negative.

Write `change.json` with the base, candidate, measurement citation, evidence citation, and measured files. Run the scoring gate before making any patch decision. Supply `--require-bundle` whenever project policy requires a bundle. If MCP is unavailable and a bundle is optional, omit `--bundle` and include the verified unavailability reason in the citation. Set `unavailable_reason` to null when citing a bundle.

```sh
python -m sluice.patch_gate --change change.json --bundle bundle.json > verdict.json
```

The gate retains the MCP examples and their signed deltas in the verdict. Require exit status zero and `release: true` before recommending the exact candidate. The example below shows a refused candidate with optional MCP unavailable.

```json
{
  "base": "base revision",
  "candidate": "candidate revision or diff digest",
  "measurement": "artifact or check-run reference",
  "evidence": {"bundle_id": null, "files": ["src/example.py"], "unavailable_reason": "MCP tool not configured"},
  "files": [
    {"path": "src/example.py", "complexity_delta": 4, "hotspot_delta": 0,
     "duplication_delta": 0, "duplication_unit": "duplicated lines",
     "extraction": null, "high_churn_at_base": false, "sonar_findings_unchanged": null}
  ],
  "triggers": [{"file": "src/example.py", "rule": "complexity_without_extraction"}],
  "score": "negative",
  "action": "reverse",
  "override": null,
  "release": false
}
```

- **accept** releases a neutral or positive candidate.
- **reverse** withholds the negative candidate. Remove the triggering change or revise it, then remeasure and issue a new verdict before release.
- **override** releases a negative candidate only with recorded approval from the accountable owner. Supply `--approval` with the project's trusted approval record containing `owner`, `reason`, `approval_reference`, future timezone-qualified ISO 8601 `expiry`, and the exact `base`, `candidate`, and `triggers`. The agent cannot approve its own override.

Refuse to accept or emit a structural patch if the verdict, a required citation, or any input needed to apply the thresholds is missing. Withhold a negative patch pending a completed reversal or valid override. Repeat the gate after any change to the patch or file scope.

The required protected CI re-check is the non-bypassable enforcement point. It independently remeasures the exact Git candidate, emits its own verdict, and requires a valid override trailer and trusted owner approval for a negative score. Teams can run the same re-check in a local `commit-msg` hook for earlier feedback.
