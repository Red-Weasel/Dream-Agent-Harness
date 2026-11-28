---
name: go
description: "Verify the current work, simplify justified changes, then report the evidence. Use only when the owner requests $go."
disable-model-invocation: true
---

# Go

Work on the current task and diff only. Preserve unrelated edits and the owner's constraints.

1. Verify first. Read the actual diff and acceptance criteria. Run the smallest meaningful checks for the changed behavior and important failure paths. Inspect rendered output for visual changes. Record each command and result; label unavailable checks.
2. If verification fails, diagnose and fix failures within the authorized task, then verify again. Report unrelated or blocked failures before claiming success. Do not simplify unverified work.
3. Simplify only where the diff shows a concrete redundancy, confusing branch or unnecessary abstraction. Keep behavior and public interfaces. A pass with no justified edit is a valid result; do not create cleanup work to fill this step.
4. Re-run the affected checks after meaningful edits. Inspect the final diff for accidental behavior or scope changes.
5. Report what changed, verification results and remaining limitations. Keep commit, publication, deployment and model loading outside this skill's authorization.
