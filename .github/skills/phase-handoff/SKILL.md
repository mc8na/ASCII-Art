---
name: phase-handoff
description: Implement one approved ASCII-Art phase and stop at its checkpoint
---

# Phase handoff

Use this skill only when the user explicitly requests phased or approval-gated
implementation, or an approved project plan already defines checkpoints.

Before editing:

1. Identify the exact requested phase and its approval checkpoint.
2. Preserve earlier approved behavior and the existing CLI.
3. Search for the relevant implementation and tests before adding helpers.
4. Ask for approval before any significant design change.

During implementation:

- Make only phase-related changes.
- Add focused tests for behavior that can be automated.
- Use existing conversion and session abstractions.
- Do not implement later-phase features opportunistically.

At an explicit checkpoint:

- Summarize files and behavior changed.
- Report focused and relevant suite results.
- Separate verified Linux/Codespace behavior from macOS or manual browser checks.
- List deferred integration checks explicitly.
- Stop and wait for review.

For ordinary non-phased work, continue across closely related implementation
and verification steps in the same task unless the user pauses or redirects.
