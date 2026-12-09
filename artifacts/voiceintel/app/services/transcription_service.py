import os
import time
import logging
import threading

logger = logging.getLogger(__name__)

# Use all available CPU cores for transcription. ctranslate2's default is
# conservative (often 4). Explicitly setting this to the full core count
# gives a proportional speedup on multi-core servers.
_CPU_THREADS = os.cpu_count() or 4

_model = None
_model_size = None

# Two locks, narrowly scoped:
#   _MODEL_LOAD_LOCK serializes the first-call WhisperModel instantiation so
#   two concurrent webhooks don't both try to load the model into VRAM (which
#   can OOM the GPU and crash CUDA).
#   _TRANSCRIBE_LOCK serializes calls to model.transcribe(). faster-whisper /
#   CTranslate2 inference is NOT thread-safe — concurrent transcribe() calls
#   on the same model can corrupt internal state and hang the worker. On a
#   single CPU/GPU box, parallel transcription buys nothing anyway because
#   the model already saturates the device.
_MODEL_LOAD_LOCK = threading.Lock()
_TRANSCRIBE_LOCK = threading.Lock()


def _get_model(model_size="base"):
    global _model, _model_size
    if _model is not None and _model_size == model_size:
        return _model

    with _MODEL_LOAD_LOCK:
        # Re-check after acquiring the lock — another thread may have loaded
        # the model while we were waiting.
        if _model is not None and _model_size == model_size:
            return _model

        try:
            from faster_whisper import WhisperModel
        except ImportError:
            logger.warning("faster-whisper not installed. Run: pip install faster-whisper")
            return None

        # Detect CUDA without requiring torch — ctranslate2 handles device selection
        try:
            import ctranslate2
            providers = ctranslate2.get_supported_compute_types("cuda")
            device = "cuda"
            compute_type = "float16"
            logger.info("CUDA available — using GPU for transcription")
        except Exception:
            device = "cpu"
            compute_type = "int8"
            logger.info("No CUDA — using CPU for transcription")

        try:
            logger.info(
                f"Loading Whisper model '{model_size}' on {device} ({compute_type}) "
                f"with {_CPU_THREADS} CPU threads"
            )
            model_kwargs = dict(device=device, compute_type=compute_type)
            if device == "cpu":
                model_kwargs["cpu_threads"] = _CPU_THREADS
            _model = WhisperModel(model_size, **model_kwargs)
            _model_size = model_size
            logger.info("Whisper model loaded successfully")
            return _model
        except Exception as e:
            logger.error(f"Failed to load Whisper model: {e}")
            return None


class TranscriptionService:
    def __init__(self, model_size="base"):
        self.model_size = model_size

    def transcribe(
        self,
        file_path: str,
        word_timestamps: bool = False,
        vad_filter: bool = True,
        drop_unlikely_speech: bool = False,
    ) -> dict:
        start = time.time()
        result = {
            "text": None,
            "language": None,
            "segments": [],
            "words": [],
            "processing_time": None,
            "error": None,
        }

        if not os.path.exists(file_path):
            result["error"] = f"Audio file not found: {file_path}"
            return result

        model = _get_model(self.model_size)

        if model is None:
            result["error"] = "Whisper model could not be loaded. Check logs for details."
            return result

        try:
            # Serialize transcribe() — see _TRANSCRIBE_LOCK comment above.
            # Note: faster-whisper returns a generator, so the lock must wrap
            # the full segment-consumption loop (the actual decoding work
            # happens lazily as we iterate).
            with _TRANSCRIBE_LOCK:
                segments_gen, info = model.transcribe(
                    file_path,
                    beam_size=5,
                    vad_filter=vad_filter,
                    vad_parameters={"min_silence_duration_ms": 500} if vad_filter else None,
                    word_timestamps=word_timestamps,
                )

                segments_list = []
                words_list = []
                full_text_parts = []

                for seg in segments_gen:
                    # Whisper's own "this was not speech" signal: high
                    # no-speech probability with low decoding confidence.
                    # Used for single-speaker channels, where leftover bleed
                    # can otherwise be hallucinated into words.
                    if drop_unlikely_speech and (
                        getattr(seg, "no_speech_prob", 0.0) > 0.6
                        and getattr(seg, "avg_logprob", 0.0) < -1.0
                    ):
                        continue
                    text = seg.text.strip()
                    segments_list.append({
                        "start": round(seg.start, 2),
                        "end":   round(seg.end, 2),
                        "text":  text,
                    })
                    full_text_parts.append(text)
                    for w in getattr(seg, "words", None) or []:
                        w_text = getattr(w, "word", "") or ""
                        if not w_text.strip():
                            continue
                        words_list.append({
                            "start": round(float(w.start), 3),
                            "end":   round(float(w.end), 3),
                            "word":  w_text,
                        })

                result["text"] = " ".join(full_text_parts)
                result["language"] = info.language
                result["segments"] = segments_list
                result["words"] = words_list
                result["processing_time"] = round(time.time() - start, 2)

            logger.info(
                f"Transcribed '{file_path}' in {result['processing_time']}s — "
                f"lang={result['language']}, segments={len(segments_list)}"
            )
        except Exception as e:
            # faster-whisper raises "max() arg is an empty sequence" (and a few
            # similar internal errors) when its VAD filter trims the entire
            # clip — i.e. there is no detectable speech. Treat that as a clean
            # no-speech result rather than a hard transcription error so the
            # pipeline marks the voicemail as "no_speech" instead of "error".
            msg = str(e)
            no_speech_signatures = (
                "max() arg is an empty sequence",
                "min() arg is an empty sequence",
                "empty sequence",
            )
            if any(sig in msg for sig in no_speech_signatures):
                logger.info(f"No speech detected in {file_path} (VAD trimmed all audio)")
                result["text"] = ""
                result["segments"] = []
                result["processing_time"] = round(time.time() - start, 2)
            else:
                logger.error(f"Transcription error for {file_path}: {e}")
                result["error"] = msg
                result["processing_time"] = round(time.time() - start, 2)

        return result

    def transcribe_stereo_channels(
        self,
        file_path: str,
        output_dir: str,
        agent_channel: str = "left",
        mixed_transcription: dict | None = None,
    ) -> dict:
        """
        Produce Agent/Caller turns for a stereo Five9 recording.

        Each channel is reduced to the stretches where it carries its own
        speaker (cross-channel bleed is dropped), then transcribed independently, so
        every word comes from the audio of the person who said it. Roles come
        from the channel mapping, not an AI guess.

        `mixed_transcription` is accepted for call compatibility; the mixed
        transcript remains the record's full text, but its timings are not
        used for attribution because Whisper word timings drift at speaker
        changes.

        On any error no labels are returned and the caller keeps the mixed
        transcript.
        """
        from app.services import audio_service

        agent_channel = (agent_channel or "left").lower()
        if agent_channel not in {"left", "right"}:
            return {
                "speaker_segments": [],
                "error": (
                    f"Invalid Five9 agent channel {agent_channel!r}; "
                    "configure 'left' or 'right'."
                ),
            }

        paths, split_error = audio_service.split_stereo_channels(file_path, output_dir)
        if split_error:
            return {"speaker_segments": [], "error": split_error}

        temp_files = list(paths.values())
        caller_channel = "right" if agent_channel == "left" else "left"
        roles = {agent_channel: "agent", caller_channel: "caller"}
        try:
            masks, mask_error = audio_service.build_channel_activity_masks(paths)
            if mask_error:
                return {"speaker_segments": [], "error": mask_error}

            channel_words = {}
            for channel in ("left", "right"):
                if not masks[channel].any():
                    channel_words[channel] = []
                    continue
                compact_path = paths[channel][:-4] + "_speech.wav"
                temp_files.append(compact_path)
                time_map = audio_service.write_compacted_channel(
                    paths[channel], masks[channel], compact_path
                )
                # Silence is already removed (only this speaker's stretches
                # remain, separated by fixed pauses), so Whisper's own VAD is
                # disabled; its chunk joining misplaces boundary words.
                channel_result = self.transcribe(
                    compact_path,
                    word_timestamps=True,
                    vad_filter=False,
                    drop_unlikely_speech=True,
                )
                if channel_result.get("error"):
                    return {
                        "speaker_segments": [],
                        "error": f"{channel.title()} channel: {channel_result['error']}",
                    }
                channel_words[channel] = audio_service.restore_word_times(
                    channel_result.get("words") or [], time_map
                )
        finally:
            for path in temp_files:
                try:
                    os.remove(path)
                except OSError:
                    pass

        speaker_segments = build_speaker_turns(
            {roles[ch]: words for ch, words in channel_words.items()}
        )
        if not speaker_segments:
            return {
                "speaker_segments": [],
                "error": "No speech found in either stereo channel.",
            }

        logger.info(
            "Stereo speaker transcription completed for %s — %d labeled turns "
            "(agent channel=%s)",
            file_path,
            len(speaker_segments),
            agent_channel,
        )
        return {"speaker_segments": speaker_segments, "error": None}


_SENTENCE_END = (".", "?", "!")


def _join_words(tokens):
    text = "".join(tokens).strip()
    return " ".join(text.split())


def build_speaker_turns(words_by_speaker: dict, pause_split: float = 1.0) -> list:
    """
    Merge per-speaker word lists into ordered conversation turns.

    Each speaker's words are first grouped into sentences (split on . ? ! or
    a pause longer than `pause_split` seconds). Sentences from both speakers
    are ordered by start time and consecutive sentences from the same speaker
    are joined. Keeping sentences whole means a short backchannel ("Mm-hmm")
    spoken during the other person's sentence is shown after that sentence
    instead of cutting it in half.
    """
    sentences = []
    for speaker, words in words_by_speaker.items():
        current = []
        for word in sorted(words, key=lambda w: w["start"]):
            token = word.get("word") or ""
            if not token.strip():
                continue
            if current and float(word["start"]) - float(current[-1]["end"]) > pause_split:
                sentences.append((speaker, current))
                current = []
            current.append(word)
            if token.strip().endswith(_SENTENCE_END):
                sentences.append((speaker, current))
                current = []
        if current:
            sentences.append((speaker, current))

    sentences.sort(key=lambda item: (float(item[1][0]["start"]), 0 if item[0] == "agent" else 1))

    turns = []
    for speaker, words in sentences:
        text = _join_words(w["word"] for w in words)
        if not text:
            continue
        start = float(words[0]["start"])
        end = float(words[-1]["end"])
        if turns and turns[-1]["speaker"] == speaker:
            turns[-1]["text"] = f"{turns[-1]['text']} {text}"
            turns[-1]["end"] = round(max(turns[-1]["end"], end), 2)
        else:
            turns.append({
                "start": round(start, 2),
                "end": round(end, 2),
                "text": text,
                "speaker": speaker,
            })
    return turns
