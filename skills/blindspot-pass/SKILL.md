---
name: blindspot-pass
description: "Inspect a plan or diff for unsupported assumptions and missed failure paths when the owner requests a blindspot pass."
disable-model-invocation: true
---

# Blindspot pass

Review the named plan, current task or actual diff. Read the relevant code and existing checks before judging it.

1. List consequential assumptions about inputs, permissions, state, dependencies and user intent. Separate observed facts from assumptions.
2. Trace the changed behavior through failure, cancellation, retry, empty or partial data, concurrent changes and recovery where relevant. Check whether evidence covers each material claim.
3. Report only actionable findings. For each, give the affected file or decision, a concrete trigger, expected versus actual behavior, impact and the smallest check that could confirm it.
4. Label untested concerns as hypotheses. Do not invent a defect to fill a quota. If no concrete issue appears, say what you inspected and what remains unverified.
5. Leave edits to an explicitly requested fix. This review does not authorize new work, model calls, policy changes or publication.
