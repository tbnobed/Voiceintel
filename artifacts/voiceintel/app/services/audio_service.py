import os
import logging
import subprocess
import math
import wave
import uuid
from array import array

try:
    import numpy as _np
except ImportError:
    _np = None

logger = logging.getLogger(__name__)

SUPPORTED_FORMATS = {".wav", ".mp3", ".m4a", ".ogg", ".aac", ".flac", ".wma"}


def is_supported_audio(filename):
    ext = os.path.splitext(filename)[1].lower()
    return ext in SUPPORTED_FORMATS


def convert_audio(input_path, output_dir):
    """Convert audio to mono 16kHz WAV using FFmpeg."""
    if not os.path.exists(input_path):
        raise FileNotFoundError(f"Input file not found: {input_path}")

    os.makedirs(output_dir, exist_ok=True)

    base = os.path.splitext(os.path.basename(input_path))[0]
    output_path = os.path.join(output_dir, f"{base}_converted.wav")

    try:
        cmd = [
            "ffmpeg",
            "-i", input_path,
            "-ac", "1",
            "-ar", "16000",
            "-acodec", "pcm_s16le",
            "-y",
            output_path,
        ]
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
        )

        if result.returncode != 0:
            raise RuntimeError(f"FFmpeg error: {result.stderr}")

        logger.info(f"Converted {input_path} -> {output_path}")
        return output_path

    except FileNotFoundError:
        logger.warning("FFmpeg not found. Attempting ffmpeg-python fallback.")
        return _convert_with_ffmpeg_python(input_path, output_path)
    except subprocess.TimeoutExpired:
        raise RuntimeError("FFmpeg conversion timed out (>120s)")


def get_audio_channel_count(file_path):
    """Return the channel count for the first audio stream, or None on failure."""
    try:
        cmd = [
            "ffprobe",
            "-v", "error",
            "-select_streams", "a:0",
            "-show_entries", "stream=channels",
            "-of", "default=noprint_wrappers=1:nokey=1",
            file_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0:
            return int(result.stdout.strip())
    except (FileNotFoundError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def split_stereo_channels(input_path, output_dir):
    """
    Extract left and right audio channels as independent mono 16kHz WAV files.

    Returns (paths, error), where paths is {"left": ..., "right": ...}.
    This deliberately does not guess on mono, multi-channel, or unreadable
    audio: callers can retain their existing unlabeled transcript instead.
    """
    channel_count = get_audio_channel_count(input_path)
    if channel_count != 2:
        if channel_count is None:
            return None, "Could not determine audio channel layout."
        return None, f"Expected stereo audio; found {channel_count} channel(s)."

    os.makedirs(output_dir, exist_ok=True)
    base = os.path.splitext(os.path.basename(input_path))[0]
    extraction_id = uuid.uuid4().hex
    paths = {
        "left": os.path.join(output_dir, f"{base}_{extraction_id}_left_channel.wav"),
        "right": os.path.join(output_dir, f"{base}_{extraction_id}_right_channel.wav"),
    }

    try:
        for label, channel_index in (("left", 0), ("right", 1)):
            cmd = [
                "ffmpeg",
                "-i", input_path,
                "-map", "0:a:0",
                "-filter:a", f"pan=mono|c0=c{channel_index}",
                "-ac", "1",
                "-ar", "16000",
                "-acodec", "pcm_s16le",
                "-y",
                paths[label],
            ]
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or "FFmpeg channel extraction failed.")
    except FileNotFoundError:
        return None, "FFmpeg is unavailable for stereo channel extraction."
    except subprocess.TimeoutExpired:
        return None, "Stereo channel extraction timed out."
    except Exception as exc:
        for path in paths.values():
            try:
                os.remove(path)
            except OSError:
                pass
        return None, f"Stereo channel extraction failed: {exc}"

    logger.info("Extracted stereo channels from %s", input_path)
    return paths, None


def _load_mono_pcm(wav_path):
    """Load a mono 16-bit PCM WAV as (sample_rate, samples) for fast RMS slicing."""
    with wave.open(wav_path, "rb") as audio:
        if audio.getnchannels() != 1 or audio.getsampwidth() != 2:
            raise ValueError("Unsupported extracted channel format.")
        rate = audio.getframerate()
        raw = audio.readframes(audio.getnframes())
    if _np is not None:
        samples = _np.frombuffer(raw, dtype="<i2")
    else:
        samples = array("h")
        samples.frombytes(raw)
    return rate, samples


def _rms_slice(samples, rate, start, end):
    """Compute RMS amplitude for [start, end] seconds of 16-bit PCM samples."""
    total_len = len(samples)
    if total_len == 0:
        return 0.0
    first = max(0, int(float(start) * rate))
    last = min(total_len, max(first + 1, int(float(end) * rate)))
    if first >= last:
        return 0.0
    if _np is not None:
        chunk = samples[first:last].astype(_np.float64)
        return float(_np.sqrt(_np.mean(chunk * chunk)))
    chunk = samples[first:last]
    total = sum(s * s for s in chunk)
    return math.sqrt(total / len(chunk))


def _estimate_noise_floor(samples, rate):
    """
    Estimate steady background hum/hiss on a channel using the 10th-percentile
    RMS over 0.25s frames. Returns 0.0 if the channel has no quiet frames
    (e.g., a continuous single-speaker monologue) so voice energy is never
    subtracted.
    """
    frame_len = max(1, int(rate * 0.25))
    n_frames = len(samples) // frame_len
    if n_frames < 4:
        return 0.0
    if _np is not None:
        trimmed = samples[:n_frames * frame_len].reshape(n_frames, frame_len).astype(_np.float64)
        frame_rms = _np.sqrt(_np.mean(trimmed * trimmed, axis=1))
        p10 = float(_np.percentile(frame_rms, 10))
        p90 = float(_np.percentile(frame_rms, 90))
    else:
        frame_rms = sorted(
            math.sqrt(sum(s * s for s in samples[i * frame_len:(i + 1) * frame_len]) / frame_len)
            for i in range(n_frames)
        )
        p10 = frame_rms[max(0, int(0.10 * (n_frames - 1)))]
        p90 = frame_rms[min(n_frames - 1, int(0.90 * (n_frames - 1)))]
    if p90 <= 0 or p10 >= 0.2 * p90:
        return 0.0
    return p10


def _join_word_tokens(tokens):
    """Join Whisper word tokens into natural text whether or not they carry leading spaces."""
    parts = []
    for tok in tokens:
        if not tok:
            continue
        if parts and not tok[0].isspace() and not parts[-1][-1].isspace() and tok[0] not in ".,!?;:)'\"":
            parts.append(" ")
        parts.append(tok)
    return "".join(parts).strip()


def _label_words_by_channel(channel_data, words, agent_channel="left"):
    """
    Assign each Whisper word to the louder stereo channel, then merge
    consecutive same-speaker words into clean Agent/Caller turns.

    This handles two realities of phone recordings that break segment-level
    gating:
      1. Whisper frequently merges quick exchanges ("Are you still there?
         Mm-hmm. Okay.") into one segment; word timestamps let us split at
         the exact speaker change.
      2. Brief overlaps/backchannels ("Mm-hmm", "Uh-huh") happen on almost
         every multi-minute call; ambiguous words inherit their surrounding
         speaker instead of discarding labels for the entire recording.

    A recording-wide separation guard still rejects dual-mono / unseparated
    files so we never publish guessed labels.
    """
    left_rate, left_samples = channel_data["left"]
    right_rate, right_samples = channel_data["right"]
    left_floor = _estimate_noise_floor(left_samples, left_rate)
    right_floor = _estimate_noise_floor(right_samples, right_rate)

    scored = []
    voiced_count = 0
    confident_count = 0
    speech_floor = 40.0
    min_ratio = 1.25

    for item in words:
        raw_word = item.get("word") or item.get("text") or ""
        if not raw_word.strip():
            continue
        w_start = float(item.get("start", 0.0))
        w_end = float(item.get("end", w_start))
        if w_end < w_start:
            w_end = w_start
        # Pad ultra-short words (<60ms) slightly so RMS isn't measured on a
        # handful of samples.
        measure_start, measure_end = w_start, w_end
        if measure_end - measure_start < 0.06:
            pad = (0.06 - (measure_end - measure_start)) / 2.0
            measure_start = max(0.0, measure_start - pad)
            measure_end = measure_end + pad

        left_sig = max(0.0, _rms_slice(left_samples, left_rate, measure_start, measure_end) - left_floor)
        right_sig = max(0.0, _rms_slice(right_samples, right_rate, measure_start, measure_end) - right_floor)
        louder = max(left_sig, right_sig)
        quieter = min(left_sig, right_sig)

        channel = None
        ratio = 1.0
        if louder >= speech_floor:
            voiced_count += 1
            ratio = louder / max(quieter, 1.0)
            if ratio >= min_ratio:
                channel = "left" if left_sig > right_sig else "right"
                confident_count += 1

        scored.append({
            "start": w_start,
            "end": w_end,
            "word": raw_word,
            "channel": channel,
            "ratio": ratio,
        })

    if not scored:
        return [], "No spoken words found for stereo speaker labeling."

    # Reject dual-mono / unseparated recordings where neither channel
    # consistently leads.
    if voiced_count == 0 or confident_count == 0 or (confident_count / voiced_count) < 0.35:
        return [], (
            "Stereo channels are not sufficiently separated for speaker labeling; "
            "mixed transcript retained."
        )

    # Resolve overlapped or quiet words by inheriting from the nearest
    # confident speaker (preferring the ongoing speaker).
    last_channel = None
    for entry in scored:
        if entry["channel"] is not None:
            last_channel = entry["channel"]
        elif last_channel is not None:
            entry["channel"] = last_channel

    # Backfill any leading unresolved words before the first confident word.
    first_channel = next((e["channel"] for e in scored if e["channel"] is not None), None)
    for entry in scored:
        if entry["channel"] is None:
            entry["channel"] = first_channel
        else:
            break

    # Smooth isolated weak 1-word flips mid-clause (e.g., a stray bleed spike
    # on a function word) while preserving genuine backchannels ("Yeah.",
    # "Mm-hmm.", "Okay.") that have clear dominance or sit at a pause/sentence
    # boundary.
    n = len(scored)
    for i in range(1, n - 1):
        prev_e, curr_e, next_e = scored[i - 1], scored[i], scored[i + 1]
        if (
            prev_e["channel"] == next_e["channel"]
            and curr_e["channel"] != prev_e["channel"]
            and curr_e["ratio"] < 1.5
            and (curr_e["start"] - prev_e["end"]) < 0.15
            and (next_e["start"] - curr_e["end"]) < 0.15
            and not prev_e["word"].rstrip().endswith((".", "?", "!"))
        ):
            curr_e["channel"] = prev_e["channel"]

    # Group consecutive words with the same channel into Agent/Caller turns.
    turns = []
    cur_channel = None
    cur_start = 0.0
    cur_end = 0.0
    cur_tokens = []

    for entry in scored:
        ch = entry["channel"]
        if ch != cur_channel:
            if cur_tokens:
                text = _join_word_tokens(cur_tokens)
                if text:
                    turns.append({
                        "start": round(cur_start, 2),
                        "end": round(cur_end, 2),
                        "text": text,
                        "speaker": "agent" if cur_channel == agent_channel else "caller",
                    })
            cur_channel = ch
            cur_start = entry["start"]
            cur_end = entry["end"]
            cur_tokens = [entry["word"]]
        else:
            cur_end = max(cur_end, entry["end"])
            cur_tokens.append(entry["word"])

    if cur_tokens:
        text = _join_word_tokens(cur_tokens)
        if text:
            turns.append({
                "start": round(cur_start, 2),
                "end": round(cur_end, 2),
                "text": text,
                "speaker": "agent" if cur_channel == agent_channel else "caller",
            })

    if not turns:
        return [], "Stereo speaker labeling produced no turns; mixed transcript retained."
    return turns, None


def label_segments_by_channel(channel_paths, segments, agent_channel="left", words=None):
    """
    Assign already-transcribed speech to the consistently louder stereo channel.

    When word-level timestamps (`words`) are supplied, each word is attributed
    to its dominant channel and consecutive same-speaker words are grouped into
    Agent/Caller turns. This splits merged Whisper segments cleanly at speaker
    boundaries and tolerates brief backchannel overlaps ("Mm-hmm", "Okay")
    without discarding labels for the rest of the call.

    When `words` is omitted, falls back to strict segment-level checking so a
    merged multi-speaker segment is never mislabeled as one speaker.
    """
    if agent_channel not in {"left", "right"}:
        return [], f"Invalid Five9 agent channel {agent_channel!r}."

    try:
        channel_data = {
            channel: _load_mono_pcm(channel_paths[channel])
            for channel in ("left", "right")
        }
    except (OSError, wave.Error, ValueError) as exc:
        return [], f"Could not read extracted stereo channels: {exc}"

    if words:
        return _label_words_by_channel(channel_data, words, agent_channel=agent_channel)

    def rms_for_window(channel, start, end):
        rate, samples = channel_data[channel]
        return _rms_slice(samples, rate, start, end)

    labeled = []
    for segment in segments or []:
        text = (segment.get("text") or "").strip()
        if not text:
            continue
        start = segment.get("start", 0)
        end = segment.get("end", start)
        # Without word timestamps, a Whisper "segment" is not guaranteed to be
        # a single speaker turn. Check dominance over short windows and reject
        # the labeled view if the active channel switches, overlaps materially,
        # or has no clear voice.
        window_size = 0.12
        windows = []
        cursor = float(start)
        while cursor < float(end):
            window_end = min(float(end), cursor + window_size)
            windows.append((
                rms_for_window("left", cursor, window_end),
                rms_for_window("right", cursor, window_end),
            ))
            cursor = window_end
        if not windows:
            return [], (
                "Stereo channels were not distinct for every transcript turn; "
                "mixed transcript retained."
            )

        peak_rms = max(max(left_rms, right_rms) for left_rms, right_rms in windows)
        speech_floor = max(40.0, peak_rms * 0.12)
        active_channels = set()
        for left_rms, right_rms in windows:
            louder = max(left_rms, right_rms)
            quieter = min(left_rms, right_rms)
            if louder < speech_floor:
                continue  # silence between spoken words
            if louder / max(quieter, 1) < 1.25:
                return [], (
                    "Stereo channels overlapped for a transcript turn; "
                    "mixed transcript retained."
                )
            active_channels.add("left" if left_rms > right_rms else "right")

        if len(active_channels) != 1:
            return [], (
                "Stereo channels were not distinct for every transcript turn; "
                "mixed transcript retained."
            )

        active_channel = active_channels.pop()
        labeled.append({
            "start": start,
            "end": end,
            "text": segment["text"],
            "speaker": "agent" if active_channel == agent_channel else "caller",
        })

    return labeled, None


def _convert_with_ffmpeg_python(input_path, output_path):
    try:
        import ffmpeg
        (
            ffmpeg
            .input(input_path)
            .output(output_path, ac=1, ar=16000, acodec="pcm_s16le")
            .overwrite_output()
            .run(capture_stdout=True, capture_stderr=True)
        )
        return output_path
    except Exception as e:
        logger.error(f"ffmpeg-python conversion failed: {e}")
        logger.info(f"Falling back to original file: {input_path}")
        return input_path


def get_audio_duration(file_path):
    """Get duration in seconds using FFprobe."""
    try:
        cmd = [
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            file_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0:
            return float(result.stdout.strip())
    except Exception:
        pass

    try:
        import ffmpeg
        probe = ffmpeg.probe(file_path)
        return float(probe["format"]["duration"])
    except Exception:
        pass

    return None


def get_file_size(file_path):
    try:
        return os.path.getsize(file_path)
    except Exception:
        return None
