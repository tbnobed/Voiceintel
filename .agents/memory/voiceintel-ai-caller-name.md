---
name: VoiceIntel AI caller name extraction
description: Why Phi-3 caller names must be grounded in the caller's own words, and prompt pitfalls
---

Rule: never put a concrete example name in the Phi-3 prompt, and only accept a
CALLER NAME whose every word is spoken in the transcript (caller turns only on
Five9 calls with Agent/Caller labels). Existing rows are re-checked on boot.

**Why:** Phi-3 mini copied the surname from a prompt example ("David Gorman")
onto nearly every recording, and on two-party calls it used the agent's greeting
("John from Trinity Broadcasting Network") as the caller's name because it saw
an unlabeled transcript.

**How to apply:** any change to the summary prompt or name parsing keeps the
grounding check; give the model Agent:/Caller: lines for calls.
