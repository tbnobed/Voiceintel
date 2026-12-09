---
name: VoiceIntel stereo Agent/Caller labels
description: How Five9 stereo recordings must be labeled, and why whole-channel transcription mislabels turns
---

# Five9 stereo Agent/Caller labeling

Five9 stereo recordings have cross-channel bleed, and Whisper segments are not
guaranteed single-speaker turns. Two approaches were tried:

1. **Rejected:** transcribe each channel independently and label everything
   from a channel with one role. Bleed lets Whisper pick up both speakers on
   one channel, so consecutive Agent/Caller turns all get labeled Agent
   (user-reported bug).
2. **Rejected:** segment-level all-or-nothing RMS gating. On real multi-minute
   Five9 calls, Whisper merges quick exchanges ("Are you still there? Mm-hmm.
   Okay.") into one segment and brief backchannel overlaps happen constantly,
   causing 100% of real calls to be rejected.
3. **Current:** transcribe mixed audio once with `word_timestamps=True`,
   attribute each word to the louder stereo channel (after 10th-percentile
   noise-floor subtraction when quiet frames exist), resolve overlapped/quiet
   words from the surrounding speaker, smooth weak mid-clause 1-word flips,
   and group consecutive same-speaker words into Agent/Caller turns.

**Why:** labels must be deterministic, avoid cross-channel bleed duplication,
split merged exchanges at word boundaries, and tolerate natural backchanneling
while still rejecting unseparated dual-mono audio (<35% of voiced words having
>=1.25x channel dominance). Segment-level strict rejection stays as fallback
when word timestamps are unavailable.

**How to apply:**
- Agent channel side is `FIVE9_AGENT_CHANNEL` (default `left`); verify against
  a known call before trusting labels in a new deployment.
- Reprocessing must recompute or clear `speaker_segments` /
  `speaker_label_error` — stale labels describing an old transcript are a
  correctness bug.
- Channel-split temp files need per-call unique names (uuid suffix); Five9
  basenames collide across concurrent imports.
- Only `source='sftp'` records get labels; email voicemails and legacy rows
  stay on the mixed transcript. Production requires a Docker image rebuild to
  pick this up.
