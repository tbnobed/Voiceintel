import os
import logging
import subprocess
import wave
import uuid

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
    """Load a mono 16-bit PCM WAV as (sample_rate, numpy int16 samples)."""
    with wave.open(wav_path, "rb") as audio:
        if audio.getnchannels() != 1 or audio.getsampwidth() != 2:
            raise ValueError("Unsupported extracted channel format.")
        rate = audio.getframerate()
        raw = audio.readframes(audio.getnframes())
    return rate, _np.frombuffer(raw, dtype="<i2")


def _frame_rms(samples, frame_len):
    n_frames = len(samples) // frame_len
    if n_frames == 0:
        return _np.zeros(0)
    frames = samples[:n_frames * frame_len].reshape(n_frames, frame_len).astype(_np.float64)
    return _np.sqrt(_np.mean(frames * frames, axis=1))


def _noise_floor(frame_rms):
    """Steady hum/hiss level (10th percentile), or 0 when the channel has no quiet frames."""
    if len(frame_rms) < 20:
        return 0.0
    p10 = float(_np.percentile(frame_rms, 10))
    p90 = float(_np.percentile(frame_rms, 90))
    if p90 <= 0 or p10 >= 0.2 * p90:
        return 0.0
    return p10


def _dilate(mask, radius):
    if radius <= 0 or not mask.any():
        return mask.copy()
    kernel = _np.ones(2 * radius + 1)
    return _np.convolve(mask.astype(_np.float64), kernel, mode="same") > 0


def _close_gaps(mask, radius):
    """Morphological closing: fill silent gaps shorter than ~2*radius frames."""
    return ~_dilate(~_dilate(mask, radius), radius)


FRAME_SECONDS = 0.02


def build_channel_activity_masks(channel_paths):
    """
    Decide, frame by frame (20 ms), where each stereo channel carries its OWN
    speaker rather than bleed from the other side.

    Five9 stereo files contain cross-channel bleed: the agent is faintly
    audible on the caller channel and vice versa. Transcribing a raw channel
    therefore picks up both people. Bleed is always much quieter than the
    voice it leaks from, so a channel is kept only where it is speech-level
    AND not far quieter than the other channel. Genuine overlapping speech
    (both people talking) keeps both channels.

    Returns ({"left": mask, "right": mask, "rate": int, "frame_len": int}, error).
    """
    if _np is None:
        return None, "numpy is required for stereo speaker separation."
    try:
        rate_l, left = _load_mono_pcm(channel_paths["left"])
        rate_r, right = _load_mono_pcm(channel_paths["right"])
    except (OSError, wave.Error, ValueError) as exc:
        return None, f"Could not read extracted stereo channels: {exc}"
    if rate_l != rate_r:
        return None, "Extracted stereo channels have mismatched sample rates."

    frame_len = max(1, int(rate_l * FRAME_SECONDS))
    l_rms = _frame_rms(left, frame_len)
    r_rms = _frame_rms(right, frame_len)
    n = min(len(l_rms), len(r_rms))
    if n == 0:
        return None, "Stereo recording is empty."
    l_rms, r_rms = l_rms[:n], r_rms[:n]
    l_sig = _np.maximum(l_rms - _noise_floor(l_rms), 0.0)
    r_sig = _np.maximum(r_rms - _noise_floor(r_rms), 0.0)

    louder = _np.maximum(l_sig, r_sig)
    peak = float(_np.percentile(louder, 95))
    if peak < 40.0:
        return None, "No speech found in either stereo channel."

    loud = louder >= max(40.0, 0.15 * peak)
    if int(loud.sum()) < 10:
        return None, "No speech found in either stereo channel."
    ratio = _np.minimum(l_sig, r_sig)[loud] / _np.maximum(louder[loud], 1.0)
    bleed = float(_np.median(ratio))
    if bleed > 0.6:
        return None, (
            "Stereo channels are not separated (both sides carry the same audio); "
            "mixed transcript retained."
        )
    # Keep a channel when it is within this fraction of the other channel.
    # Bleed sits around `bleed`; real speech (including true overlap) is far
    # above it.
    keep = min(0.6, max(0.25, bleed * 3.0))

    def channel_mask(sig, other):
        p95 = float(_np.percentile(sig, 95))
        floor = max(40.0, 0.08 * max(p95, peak * 0.25))
        active = (sig >= floor) & (sig >= keep * other)
        # Fill short pauses between words (<~300 ms), then pad edges by
        # 200 ms so word onsets/offsets are never clipped.
        active = _close_gaps(active, int(0.15 / FRAME_SECONDS))
        # Drop isolated bursts shorter than 200 ms: real words and even
        # backchannels ("Mm-hmm") last longer, while loud bleed peaks don't.
        min_frames = int(0.2 / FRAME_SECONDS)
        for run_start, run_end in mask_runs(active, 1.0):
            if int(run_end - run_start) < min_frames:
                active[int(run_start):int(run_end)] = False
        return _dilate(active, int(0.2 / FRAME_SECONDS))

    return {
        "left": channel_mask(l_sig, r_sig),
        "right": channel_mask(r_sig, l_sig),
        "rate": rate_l,
        "frame_len": frame_len,
    }, None


def mask_runs(frame_mask, frame_seconds=FRAME_SECONDS):
    """Return [(start_s, end_s), ...] for each contiguous active stretch."""
    runs = []
    padded = _np.concatenate([[False], frame_mask.astype(bool), [False]])
    edges = _np.flatnonzero(padded[1:] != padded[:-1])
    for start, end in zip(edges[0::2], edges[1::2]):
        runs.append((start * frame_seconds, end * frame_seconds))
    return runs


def write_compacted_channel(channel_path, frame_mask, output_path, gap_seconds=1.0):
    """
    Write only the active stretches of a mono channel, separated by a fixed
    silent gap, and return the time map needed to restore original timings.

    Whisper's own VAD concatenates speech chunks with no pause between them,
    so the first word after a long silence can be assigned to the previous
    chunk. Inserting a clear, fixed pause between stretches keeps word
    boundaries unambiguous while still skipping long silences.

    Returns a list of {"orig_start", "orig_end", "compact_start"} in seconds.
    """
    rate, samples = _load_mono_pcm(channel_path)
    gap = _np.zeros(int(rate * gap_seconds), dtype=_np.float64)
    ramp = max(1, int(rate * 0.01))
    pieces = []
    time_map = []
    cursor = 0.0
    for orig_start, orig_end in mask_runs(frame_mask):
        first = int(orig_start * rate)
        last = min(len(samples), int(orig_end * rate))
        if last <= first:
            continue
        piece = samples[first:last].astype(_np.float64)
        fade = min(ramp, len(piece) // 2)
        if fade > 0:
            envelope = _np.linspace(0.0, 1.0, fade)
            piece[:fade] *= envelope
            piece[-fade:] *= envelope[::-1]
        if pieces:
            pieces.append(gap)
            cursor += gap_seconds
        time_map.append({
            "orig_start": first / rate,
            "orig_end": last / rate,
            "compact_start": cursor,
        })
        pieces.append(piece)
        cursor += len(piece) / rate
    data = _np.concatenate(pieces) if pieces else _np.zeros(0)
    with wave.open(output_path, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(_np.clip(data, -32768, 32767).astype("<i2").tobytes())
    return time_map


def restore_word_times(words, time_map):
    """
    Map word timings from a compacted channel back to the original recording.
    Each word belongs to the stretch containing its midpoint (or the nearest
    stretch if it falls in an inserted gap) and is clamped inside it.
    """
    if not time_map:
        return []
    restored = []
    for word in words:
        start = float(word["start"])
        end = max(start, float(word["end"]))
        mid = (start + end) / 2.0

        def distance(entry):
            seg_start = entry["compact_start"]
            seg_end = seg_start + (entry["orig_end"] - entry["orig_start"])
            if seg_start <= mid <= seg_end:
                return 0.0
            return min(abs(mid - seg_start), abs(mid - seg_end))

        entry = min(time_map, key=distance)
        length = entry["orig_end"] - entry["orig_start"]
        rel_start = min(max(start - entry["compact_start"], 0.0), length)
        rel_end = min(max(end - entry["compact_start"], rel_start), length)
        restored.append({
            **word,
            "start": round(entry["orig_start"] + rel_start, 3),
            "end": round(entry["orig_start"] + rel_end, 3),
        })
    return restored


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
