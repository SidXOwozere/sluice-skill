---
name: sluice-evidence
description: Use the Sluice MCP to retrieve and attach locked historical evidence before proposing or reviewing a structural change in a Neuromancer workflow.
---

# Sluice evidence for Neuromancer

Use Sluice during planning, once you know the affected repository-relative files and before proposing a structural change. The project architecture contract, requirements, and current checks govern the decision.

## Before proposing a change

1. Call `retrieve_similar_follies` with the proposed files, a specific intent naming the behavior to preserve, and `include_observed_repairs: true`. Prefer exact-file matches and examples that match both the task and the issue.
2. If `requires_bundle` is true, attach the returned `bundle_id` and covered file scope to the existing work item **before proposing any structural change**. This applies to any non-zero historical hotspot score, complexity delta, or hotspot delta on an affected file. If a required bundle is unavailable, record the evidence gap and withhold the structural proposal for those files.
3. Inspect the cited before/after diff before treating any metric change as a solution. If Sonar findings are zero and complexity or hotspot risk rose, inspect where the risk came from and what behavior the change preserves. A finding that disappears can also indicate a feature removal, a relocation, or a threshold crossing. Record the few evidence IDs that affect the proposed decision and the current check that will verify it.
4. When the file scope changes, call `local_hotspots` for the new files and attach its bundle ID before expanding the structural proposal if required. A null tip or delta indicates missing coverage. The attachment flag covers the entire requested scope even when the response trims hotspot details.

## Evidence gate before a patch decision

When a file-scoped bundle is present, assess each candidate before choosing, approving, or emitting a patch. State exactly one of these assessments for each candidate:

- “repeats the cited risk pattern”
- “avoids the cited risk pattern”
- “reverses the cited risk pattern”

Attach the bundle ID, the cited evidence entry, and an actual signed complexity or hotspot delta from that entry to each assessment. Inspect the historical and candidate diffs before classifying the pattern. A missing assessment, a generic approval, or a delta unsupported by the bundle fails the gate. Withhold the patch or decision until the assessment is recorded.

## Review

Use the same bundle and covered file scope recorded during planning. If a structural change to a risky file lacks its bundle, treat the review evidence as incomplete until the attachment is present. Inspect the candidate diff and supported entry points. Check whether complexity moved elsewhere and whether the behavior to preserve still passes the project's verification. Record what the historical evidence changed in the review decision.
