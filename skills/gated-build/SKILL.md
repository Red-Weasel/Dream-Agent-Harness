---
name: gated-build
description: "Phased build-and-gate loop: pass criteria first, a fresh verifier per phase, fix exactly what it names."
---

# Gated build

A long build without checkpoints drifts. This loop makes drift cheap to catch: plan → build a phase →
an independent gate verifies it → fix or advance. Alpha is the plan, Omega is the finished build that
passed every gate. You are the orchestrator: agents do the work, you keep the plan and the gates.

1. **Plan into phases.** State the goal as outcomes that can be checked. For a large job start the
   `Planner` agent (`agent_start` with `agent`) and wait for it (`agent_wait`). Split the work into
   phases sized so no unreviewed stretch runs long. For EACH phase write its pass criteria BEFORE
   building: concrete, checkable statements (tests that must pass, behaviors that must hold, constraints
   that must not break). Save the plan with `update_plan` and `gated: true`, each phase with its
   `acceptance` checks: Dream then holds the contract, and a phase cannot be marked done without its pass.
   A phase may name its `verifier` (a saved agent).
2. **Build the phase.** One task per agent (`Software engineer` or a saved agent that fits), each with
   the files it owns; never two running agents on one file. Ask each for a last line `STATUS: DONE`,
   `PARTIAL` or `BLOCKED`. Wait with `agent_wait`; do not do their task yourself meanwhile. Gate a phase
   when its tasks are DONE. No gate-skipping, no merging two phases to dodge a checkpoint.
3. **The gate.** Call `plan_gate` with the phase and where the work is. Dream starts a FRESH read-only
   Verifier that did none of the building, gives it the checks as written, and records `PASS` or `FAIL`.
   It must verify, not read: run the checks, probe them adversarially, return numbered findings. Gates
   never edit the build. (Without `plan_gate`: `fork_verifier_agent`, or a `task` subagent with a
   read-and-verify prompt and the same contract.)
4. **Fail → fix → same gate.** Fix what the gate named and its root cause, then `plan_gate` again. Never
   argue a gate into a pass, weaken a check, or shop for a friendlier verifier. Fails never stop the
   build: after three at one gate, step back (re-read checks and findings, get another model's view,
   change the approach), then gate again. A check that is itself wrong: say which and why in `evidence`;
   the verifier decides whether to set it aside. When a fail becomes a pass, add what was caught to
   the plan's `lessons`.
5. **Pass → next phase, new gate.** Mark the phase done with its summary. Fresh eyes every checkpoint.
6. **Omega.** After the last gate: the full verification the project requires (whole test suite, docs
   updated), another model's check of the finished work when Sandman is available (`sandman_verify`),
   then report phases, gate verdicts — including the failures and what they caught — and the final
   state. Preserve intermediate results throughout so a stopped loop loses nothing.
