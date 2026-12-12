# Core concepts

## The snapshot

A dictionary maps each relative path to its complete text. Keep this original snapshot for review. A narrow prompt can help generation focus on a task, but the full map belongs in `smartapply` so untouched files remain available.

## The proposal

A model returns text. `generate_diff` extracts the fenced diff blocks. Another program can also supply a unified diff directly. Inspect which paths the patch targets and what changes it requests. The paths in a generation prompt do not restrict the paths in the response.

## The candidate

`smartapply` builds a new file map. It tries local matches and recovery first. If those fail for an ordinary hunk, it may send the file or a smaller region and the patch to the repair model. The library checks the rewrite for unexpected removals and unrelated edits. Compare resulting text and run checks for the behavior you need.

| Situation | How to handle it |
| --- | --- |
| All requested files must succeed | Use `smartapply` and keep the original dictionary if it raises |
| Partial results are useful | Use `smartapply_detailed` and check every status. A failed path keeps its original state |
| The same path appears several times | Each section reads the previous section’s result |
| A request is retried | Compare against the current snapshot. Repeating a prompt or patch can produce a different result |
| An edit changes a file on disk | Check for other writers. Successful changes to other paths can remain after an error |

## Verification

Decide what counts as success before applying an edit. For example, a timeout update could require a particular integer in the configuration, the same value in the manual and unchanged text elsewhere. A successful model response, a parseable diff and a passing test each establish something different.

See the [API reference](api.md), [bounded verification](examples/automation.md) and [implementation map](concepts/architecture.md).
