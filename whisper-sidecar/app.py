import ctypes
import fcntl
import gc
import json
import os
import shutil
import tempfile
import threading
import time
import urllib.request
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile

# Before any model is loaded: with transparent huge pages this service held twice the memory (two models and a
# 10-minute piece peaked at 2036 MB, without them 1370 MB, no slower; devdogfish/trading#71).
try:
    ctypes.CDLL(None).prctl(41, 1, 0, 0, 0)  # PR_SET_THP_DISABLE
except (OSError, AttributeError):
    pass  # not Linux

from faster_whisper import WhisperModel
from media_normalization import SUPPORTED_AUDIO_EXTENSIONS, SUPPORTED_VIDEO_EXTENSIONS, normalize_media_file

DEVICE = os.getenv("WHISPER_DEVICE", "cpu")
COMPUTE_TYPE = os.getenv("WHISPER_COMPUTE_TYPE", "int8")
CPU_THREADS = int(os.getenv("WHISPER_CPU_THREADS", str(min(4, os.cpu_count() or 1))))
NUM_WORKERS = int(os.getenv("WHISPER_NUM_WORKERS", "1"))
# Two models stay loaded so a background job on `low` and an interactive one on `high`
# do not unload each other's model on every turn.
MAX_LOADED_MODELS = max(1, int(os.getenv("WHISPER_MAX_LOADED_MODELS", "2")))
# Silero VAD skips silence before decoding: a call recording side is mostly the other person
# talking, and Whisper invents "Thank you." over silence. Interactive only: VAD runs over the whole
# file inside the first turn, which for a 10-minute background piece would hold the turn ~a minute.
VAD_FILTER = os.getenv("WHISPER_VAD_FILTER", "1") not in {"0", "false", "no"}

LEVELS = {"low", "medium", "high"}
LANGUAGES = {"en", "de"}
# interactive: someone waits for this answer (a voice note, a call recording).
# background: bulk work (podcast episodes) that yields to interactive requests.
# check: a second reading with the large model, sent one 30 s window per request. This service never loads that
# model itself: it waits until interactive requests have been quiet for CHECK_QUIET_SECONDS and forwards the request
# to the check unit (the same app with WHISPER_ROLE=check, its own memory cap, killed first when memory runs out).
# Nobody waits long: a second reading that cannot run now is answered 503 and asked for again later. The check unit
# reads only while no live stream is transcribed, the guest has room for the large model and for this service at its
# peak, and no Audio Analysis step runs (both hold HEAVY_LOCK, so the two are never in memory together).
# Second readings have a daily quiet time, CHECK_WINDOW (UTC): the large model reads only inside it, and background work
# waits there for its end (its caller's request just takes longer). The clock ends it, whatever else happens.
PRIORITIES = {"interactive", "background", "check"}
# A live caller, which names its words (hotwords), waits for a short piece. faster-whisper's own remedy for a repeat loop, decoding again at five more
# temperatures, takes minutes (144-212 s for 28 s of a stream on 24 December); a short piece gets one second attempt.
LIVE_MAX_SECONDS = 40.0
LIVE_MAX_TOKENS = 200  # per 30 s window: a loop ends there; speech that fills it is read the old way
CHECK_QUIET_SECONDS = float(os.getenv("WHISPER_CHECK_QUIET_SECONDS", "90"))
CHECK_MIN_AVAILABLE_MB = int(os.getenv("WHISPER_CHECK_MIN_AVAILABLE_MB", "2200"))  # the large model's own peak
NORMAL_PEAK_MB = int(os.getenv("WHISPER_NORMAL_PEAK_MB", "2900"))
NORMAL_CGROUP = os.getenv("WHISPER_NORMAL_CGROUP", "/sys/fs/cgroup/system.slice/whisper.service")
NORMAL_URL = os.getenv("WHISPER_NORMAL_URL", "http://127.0.0.1:8001")  # whisper.service itself, not its socket
HEAVY_LOCK = os.getenv("WHISPER_HEAVY_LOCK", "/run/ai-heavy.lock")
LIVE_WITHIN_SECONDS = 90.0  # a stream sends a piece every 20-30 s
CHECK_WINDOW = os.getenv("WHISPER_CHECK_WINDOW", "07:00-07:30")  # empty: no quiet time
CHECK_WAIT_SECONDS = 10.0  # the caller gives up after 110 s, loading and decoding included
CHECK_WORKER = os.getenv("WHISPER_ROLE") == "check"
CHECK_URL = os.getenv("WHISPER_CHECK_URL", "")

DEFAULT_MODEL_MAP = {
    # Benchmarked on this ARM64 VPS: base was faster and more reliable than tiny,
    # especially for German. Keep low fast, but not useless.
    ("low", "en"): "base",
    ("low", "de"): "base",
    ("low", None): "base",
    # English gets the faster distil model that matched small.en quality in the
    # local benchmark; German needs multilingual small.
    ("medium", "en"): "distil-small.en",
    ("medium", "de"): "small",
    ("medium", None): "small",
    # Best practical multilingual model verified on this machine.
    ("high", "en"): "large-v3-turbo",
    ("high", "de"): "large-v3-turbo",
    ("high", None): "large-v3-turbo",
}

app = FastAPI(title="girke-api whisper sidecar")
_models: "OrderedDict[str, WhisperModel]" = OrderedDict()
_in_use: dict[str, int] = {}
_model_lock = threading.Lock()


def quiet_time() -> bool | None:
    """Whether the daily window of the second readings is on now; None when none is set."""
    if not CHECK_WINDOW:
        return None
    start, end = CHECK_WINDOW.split("-")
    return start <= time.strftime("%H:%M", time.gmtime()) < end


class Scheduler:
    """One transcription computes at a time. Interactive requests go first and run whole;
    background requests compute one decoding window per turn, so a waiting interactive
    request starts after at most one window instead of after a whole episode."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self.busy = False
        self.in_work: str | None = None
        self.interactive_waiting = 0
        self.background_waiting = 0
        self.interactive_done = float("-inf")

    def _quiet(self) -> bool:
        recent = self.interactive_done + CHECK_QUIET_SECONDS - time.monotonic() > 0
        return not (self.busy or self.interactive_waiting or recent or _middle_model_in_use())

    def interactive_age(self) -> float | None:
        """Seconds since the last interactive request ended; a live stream keeps this under its piece interval."""
        done = self.interactive_done
        return None if done == float("-inf") else round(time.monotonic() - done, 1)

    def wait_quiet(self, seconds: float) -> bool:
        """Whether nobody has used the service for a while, waiting at most `seconds` for that; holds no turn."""
        deadline = time.monotonic() + seconds
        with self._cond:
            while not self._quiet():
                if time.monotonic() >= deadline:
                    return False
                self._cond.wait(min(1.0, max(0.0, deadline - time.monotonic())))
        return True

    @contextmanager
    def turn(self, priority: str):
        with self._cond:
            if priority == "interactive":
                self.interactive_waiting += 1
                try:
                    while self.busy:
                        self._cond.wait()
                finally:
                    self.interactive_waiting -= 1
            elif priority == "check":
                while not self._quiet():
                    self._cond.wait(1)
            else:
                self.background_waiting += 1
                try:
                    while self.busy or self.interactive_waiting or quiet_time():
                        self._cond.wait(1)
                finally:
                    self.background_waiting -= 1
            self.busy = True
            self.in_work = priority
        try:
            yield
        finally:
            with self._cond:
                self.busy = False
                self.in_work = None
                if priority == "interactive":
                    self.interactive_done = time.monotonic()
                self._cond.notify_all()


scheduler = Scheduler()


def _env_key(level: str, language: str | None) -> str:
    suffix = "AUTO" if language is None else language.upper()
    return f"WHISPER_MODEL_{level.upper()}_{suffix}"


def resolve_model(level: str, language: str | None) -> str:
    legacy_model = os.getenv("WHISPER_MODEL")
    override = os.getenv(_env_key(level, language))
    if override:
        return override
    if language is None and legacy_model:
        return legacy_model
    return DEFAULT_MODEL_MAP[(level, language)]


def _is_large(model_name: str) -> bool:
    return "large" in model_name


def _is_small(model_name: str) -> bool:
    return model_name in {"tiny", "base"}


def _too_big_together(one: str, other: str) -> bool:
    """The large model fits beside `base` only: beside `small` the 4 GB guest is OOM-killed."""
    return (_is_large(one) and not _is_large(other) and not _is_small(other)) or (
        _is_large(other) and not _is_large(one) and not _is_small(one))


def _middle_model_in_use() -> bool:
    return any(count and not _is_large(name) and not _is_small(name) for name, count in list(_in_use.items()))


def _available_mb() -> float:
    try:
        with open("/proc/meminfo") as meminfo:
            for line in meminfo:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    return float("inf")


def _normal_reserve_mb() -> float:
    """What this guest's normal service may still grow by."""
    try:
        with open(f"{NORMAL_CGROUP}/memory.stat") as stat:
            for line in stat:
                if line.startswith("anon "):
                    return max(0.0, NORMAL_PEAK_MB - int(line.split()[1]) / 1024 / 1024)
    except OSError:
        pass
    return float(NORMAL_PEAK_MB)


def _room_for(model_name: str) -> bool:
    """Whether the guest can hold the model now."""
    return model_name in _models or _available_mb() >= CHECK_MIN_AVAILABLE_MB + _normal_reserve_mb()


def _live() -> bool:
    """Whether the normal service is transcribing for someone who waits, as it does all through a live stream."""
    try:
        with urllib.request.urlopen(f"{NORMAL_URL}/health", timeout=5) as answer:
            state = json.load(answer)
    except OSError:
        return False  # not running: nobody is waiting on it
    age = state.get("interactive_age")
    return bool(state.get("interactive_waiting")) or (age is not None and age < LIVE_WITHIN_SECONDS)


_heavy_lock = None  # held from the first reading until this process exits, and with it the large model


def _take_heavy_lock() -> bool:
    global _heavy_lock
    if _heavy_lock is None:
        try:
            handle = open(HEAVY_LOCK)
        except OSError:
            return False
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        _heavy_lock = handle
    return True


_loading: threading.Thread | None = None


def _load(model_name: str) -> None:
    acquire_model(model_name)
    release_model(model_name)


def require_check_may_run(model_name: str) -> None:
    if quiet_time() is False:
        raise HTTPException(status_code=503, detail="check_outside_window")
    if _live():
        raise HTTPException(status_code=503, detail="check_live_stream")
    global _loading
    if _loading is not None and _loading.is_alive():
        raise HTTPException(status_code=503, detail="check_loading")
    if not _room_for(model_name):
        raise HTTPException(status_code=503, detail="check_memory")
    if not _take_heavy_lock():
        raise HTTPException(status_code=503, detail="check_song_analysis")
    if CHECK_WORKER and model_name not in _models:
        _loading = threading.Thread(target=_load, args=(model_name,))
        _loading.start()  # loading takes longer than a caller should hold its request open: ask again
        raise HTTPException(status_code=503, detail="check_loading")


def forward_check(media_path: str, filename: str, fields: dict[str, str]) -> dict[str, object]:
    """The check unit's answer. Its death (out of memory) fails this request only."""
    boundary = uuid.uuid4().hex
    with open(media_path, "rb") as handle:
        audio = handle.read()
    body = b"".join([
        *(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
          for name, value in fields.items()),
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n\r\n'.encode(),
        audio, f"\r\n--{boundary}--\r\n".encode(),
    ])
    request = urllib.request.Request(f"{CHECK_URL}/transcribe", data=body,
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(request, timeout=3600) as answer:
            return json.load(answer)
    except OSError as error:
        raise HTTPException(status_code=503, detail="check_unavailable") from error


def acquire_model(model_name: str) -> WhisperModel:
    """The loaded model, marked in use until release_model. Loading evicts the least
    recently used idle model once MAX_LOADED_MODELS are loaded; a model in use is never unloaded."""
    with _model_lock:
        if model_name not in _models:
            for loaded_name in list(_models):
                if _too_big_together(model_name, loaded_name) and not _in_use.get(loaded_name):
                    _unload(loaded_name)
            for loaded_name in list(_models):
                if len(_models) < MAX_LOADED_MODELS:
                    break
                if not _in_use.get(loaded_name):
                    _unload(loaded_name)
            _models[model_name] = WhisperModel(
                model_name,
                device=DEVICE,
                compute_type=COMPUTE_TYPE,
                cpu_threads=CPU_THREADS,
                num_workers=NUM_WORKERS,
            )
        _models.move_to_end(model_name)
        _in_use[model_name] = _in_use.get(model_name, 0) + 1
        return _models[model_name]


def release_model(model_name: str) -> None:
    with _model_lock:
        _in_use[model_name] = max(0, _in_use.get(model_name, 0) - 1)


def _unload(model_name: str) -> None:
    model = _models.pop(model_name)
    close = getattr(model, "close", None)
    if callable(close):
        close()
    else:
        unload = getattr(getattr(model, "model", None), "unload_model", None)
        if callable(unload):
            unload()
    gc.collect()


def _cut_short(segments) -> bool:
    """A window that used up its tokens without looping: speech too fast for the limit, whose end may be lost."""
    used: dict[int, int] = {}
    for segment in segments:
        if segment.compression_ratio <= 2.4:
            used[segment.seek] = used.get(segment.seek, 0) + len(segment.tokens)
    return any(count >= LIVE_MAX_TOKENS - 10 for count in used.values())


def transcribe_live(model, media_path: str, hotwords: str | None, options: dict[str, object]):
    """A short interactive piece in at most two decodes. A repeat loop, or a few unsure words for a whole piece of
    speech, is read once more with a repeat penalty and without the hotwords (both failures come back with them);
    a segment that still loops is left out."""
    bounded = {**options, "max_new_tokens": LIVE_MAX_TOKENS, "temperature": [0.0]}
    segments, info = model.transcribe(media_path, hotwords=hotwords, **bounded)
    if info.duration > LIVE_MAX_SECONDS:
        return model.transcribe(media_path, hotwords=hotwords, **options)
    first = list(segments)
    if _cut_short(first):
        return model.transcribe(media_path, hotwords=hotwords, **options)
    if not any(segment.compression_ratio > 2.4 or segment.avg_logprob < -1.0 for segment in first):
        return first, info
    again, info = model.transcribe(media_path, repetition_penalty=1.15, **bounded)
    again = list(again)
    if _cut_short(again):
        return model.transcribe(media_path, hotwords=hotwords, **options)
    again = [segment for segment in again if segment.compression_ratio <= 2.4]
    return again or [segment for segment in first if segment.compression_ratio <= 2.4], info


def transcribe_media(model_name: str, media_path: str, language: str | None, beam_size: int, priority: str,
                     hotwords: str | None = None):
    """faster-whisper decodes lazily, one 30 s window per step of the segment iterator.
    Interactive and check work take one turn for the whole file; background work takes a turn per step.
    The model is loaded inside a turn, so it is never loaded while another request is computing."""
    model = None
    try:
        with scheduler.turn(priority):
            if priority == "check":
                require_check_may_run(model_name)
            model = acquire_model(model_name)
            options = {"language": language, "beam_size": beam_size, "condition_on_previous_text": False,
                       "vad_filter": VAD_FILTER and priority == "interactive"}
            if priority == "interactive" and hotwords:  # voice notes and calls send none: they are read as before
                segments, info = transcribe_live(model, media_path, hotwords, options)
            else:
                segments, info = model.transcribe(media_path, hotwords=hotwords, **options)
            if priority == "check":
                done = []
                for segment in segments:  # decoded one window at a time: a stream that starts stops the reading
                    done.append(segment)
                    if _live():
                        raise HTTPException(status_code=503, detail="check_live_stream")
                    if quiet_time() is False:
                        raise HTTPException(status_code=503, detail="check_outside_window")
                return done, info
            if priority != "background":
                return list(segments), info
        segment_list = []
        while True:
            with scheduler.turn(priority):
                segment = next(segments, None)
            if segment is None:
                return segment_list, info
            segment_list.append(segment)
    finally:
        if model is not None:
            release_model(model_name)


@app.get("/health")
def health() -> dict[str, object]:
    return {
        "ok": True,
        "device": DEVICE,
        "compute_type": COMPUTE_TYPE,
        "cpu_threads": CPU_THREADS,
        "loaded_models": sorted(_models.keys()),
        "busy": scheduler.busy,
        "in_work": scheduler.in_work,
        "interactive_age": scheduler.interactive_age(),
        "interactive_waiting": scheduler.interactive_waiting,
        "background_waiting": scheduler.background_waiting,
    }


@app.get("/models")
def models() -> dict[str, object]:
    return {
        "levels": sorted(LEVELS),
        "languages": sorted(LANGUAGES),
        "models": {
            level: {
                "auto": resolve_model(level, None),
                "en": resolve_model(level, "en"),
                "de": resolve_model(level, "de"),
            }
            for level in sorted(LEVELS)
        },
        "accepted_media": {
            "audio": sorted(ext.lstrip(".") for ext in SUPPORTED_AUDIO_EXTENSIONS),
            "video": sorted(ext.lstrip(".") for ext in SUPPORTED_VIDEO_EXTENSIONS),
        },
    }


@app.post("/transcribe")
def transcribe(
    file: UploadFile = File(...),
    level: str = Form("medium"),
    language: str | None = Form(None),
    priority: str = Form("interactive"),
    hotwords: str | None = Form(None),
):
    # A plain def runs in the threadpool, so the event loop keeps accepting requests while one computes.
    normalized_priority = (priority or "interactive").strip().lower()
    if normalized_priority not in PRIORITIES:
        raise HTTPException(status_code=400, detail="invalid_priority")

    normalized_level = level.strip().lower()
    if normalized_level not in LEVELS:
        raise HTTPException(status_code=400, detail="invalid_level")

    normalized_language = language.strip().lower() if language else None
    if normalized_language == "english":
        normalized_language = "en"
    elif normalized_language in {"german", "deutsch"}:
        normalized_language = "de"
    elif normalized_language == "auto":
        normalized_language = None
    if normalized_language not in LANGUAGES and normalized_language is not None:
        raise HTTPException(status_code=400, detail="invalid_language")

    forwarded = normalized_priority == "check" and not CHECK_WORKER
    if forwarded and not CHECK_URL:
        raise HTTPException(status_code=503, detail="check_off")

    if forwarded and quiet_time() is False:
        raise HTTPException(status_code=503, detail="check_outside_window")

    model_name = resolve_model(normalized_level, normalized_language)
    suffix = Path(file.filename or "audio").suffix or ".bin"
    started = time.time()

    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        shutil.copyfileobj(file.file, tmp)
        tmp_path = tmp.name

    try:
        if forwarded:
            if not scheduler.wait_quiet(CHECK_WAIT_SECONDS):
                raise HTTPException(status_code=503, detail="check_waits")
            fields = {"level": normalized_level, "language": normalized_language or "auto", "priority": "check"}
            if hotwords:
                fields["hotwords"] = hotwords
            return forward_check(tmp_path, f"audio{suffix}", fields)
        media_path = normalize_media_file(Path(tmp_path))
        segment_list, info = transcribe_media(
            model_name,
            str(media_path),
            normalized_language,
            int(os.getenv(f"WHISPER_BEAM_{normalized_level.upper()}", "1")),
            normalized_priority,
            hotwords,
        )
        response_segments = [
            {
                "start": round(segment.start, 3),
                "end": round(segment.end, 3),
                "text": segment.text.strip(),
            }
            for segment in segment_list
        ]
        text = " ".join(segment["text"] for segment in response_segments).strip()
        return {
            "text": text,
            "segments": response_segments,
            "duration_seconds": round(info.duration, 3),
            "processing_seconds": round(time.time() - started, 3),
            "level": normalized_level,
            "language": normalized_language or "auto",
            "detected_language": info.language,
            "model": model_name,
            "priority": normalized_priority,
        }
    except ValueError as exc:
        if str(exc).startswith("unsupported_media_format"):
            raise HTTPException(status_code=415, detail="unsupported_media_format") from exc
        raise
    finally:
        for path in (tmp_path, str(Path(tmp_path).with_suffix('.normalized.wav'))):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
