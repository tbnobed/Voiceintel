---
name: VoiceIntel stereo Agent/Caller labels
description: How Five9 stereo recordings must be labeled, which approaches failed on real calls, and why
---

# Five9 stereo Agent/Caller labeling

Production Five9 recordings are 2-channel stereo with cross-channel bleed.
Approaches tried, in order:

1. **Rejected:** transcribe each RAW channel and label by channel. Bleed lets
   Whisper transcribe both speakers on one channel.
2. **Rejected:** segment-level loudness gating on the mixed transcript, with
   all-or-nothing rejection. Whisper merges quick exchanges into one segment
   and backchannel overlaps are constant, so 100% of real calls were rejected.
3. **Rejected:** per-word loudness attribution on the mixed transcript (word
   timestamps). Whisper word timings drift at speaker changes, so 1-2 words at
   every boundary flipped speaker (user: "doesn't look right at all").
4. **Current:** build per-channel activity masks (20 ms frames; keep a channel
   only where it's speech-level and not far quieter than the other side, so
   bleed is dropped but true overlap is kept; drop bursts <200 ms; pad 200 ms).
   Write ONLY each channel's active stretches with fixed 1 s gaps, transcribe
   each with Whisper VAD OFF + word timestamps + drop segments Whisper flags as
   non-speech, map word times back, then build turns from whole sentences
   ordered by start time.

**Why:** words come from the audio of the person who spoke them, so labels
don't depend on fragile timestamp alignment. Whisper's built-in VAD must stay
off for channels: it joins chunks with no pause and assigns the first word
after a long silence to the earlier chunk. Recording-wide median bleed >0.6 →
treat as unseparated and keep the mixed transcript.

**How to apply:**
- Verify changes against a synthetic two-voice stereo call (TTS lines, 10-30%
  bleed, overlap, noise) run through the real Whisper model, not just unit tests.
- Agent side is `FIVE9_AGENT_CHANNEL` (default `left`).
- Reprocessing must recompute or clear `speaker_segments`/`speaker_label_error`.
- Temp channel files need uuid-unique names (Five9 basenames collide).
- Only `source='sftp'` records get labels. Production needs a Docker rebuild.
