#!/usr/bin/env python3
"""
Optional local Apple Silicon MLX speech-to-text & word-level forced alignment.

Default backend: mlx-audio (Qwen3-ASR-1.7B-8bit + Qwen3-ForcedAligner-0.6B-8bit)
Secondary fallback: mlx-whisper (whisper-large-v3-turbo)

Runs its outer CLI on macOS /usr/bin/python3 (Python 3.9, stdlib only) and
transparently re-execs inside the isolated ASR venv (~/.cache/video-jumpcut-polish/asr-venv)
when invoked as a transcription worker.
"""
from __future__ import annotations
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave

DEFAULT_VENV = os.path.expanduser("~/.cache/video-jumpcut-polish/asr-venv")
DEFAULT_QWEN_ASR = "mlx-community/Qwen3-ASR-1.7B-8bit"
DEFAULT_QWEN_ALIGNER = "mlx-community/Qwen3-ForcedAligner-0.6B-8bit"
DEFAULT_WHISPER_MODEL = "mlx-community/whisper-large-v3-turbo"
SENTENCE_END_CHARS = set("。！？!?；;")


def probe_python_backend(py_bin: str) -> dict | None:
    """Fast check whether py_bin can import mlx_audio (qwen3) or mlx_whisper."""
    if not py_bin or not os.path.isfile(py_bin) or not os.access(py_bin, os.X_OK):
        return None
    code = (
        "import importlib.util, json\n"
        "has_ma = importlib.util.find_spec('mlx_audio') is not None\n"
        "has_mw = importlib.util.find_spec('mlx_whisper') is not None\n"
        "print(json.dumps({'mlx_audio': has_ma, 'mlx_whisper': has_mw}))\n"
    )
    try:
        out = subprocess.check_output([py_bin, "-c", code], stderr=subprocess.DEVNULL, text=True, timeout=8)
        info = json.loads(out.strip().splitlines()[-1])
        if info.get("mlx_audio") or info.get("mlx_whisper"):
            info["python"] = py_bin
            return info
    except Exception:
        return None
    return None


def find_asr_backend(preferred_engine: str = "auto") -> dict | None:
    """Discover an installed MLX ASR Python environment without polluting system Python."""
    candidates: list[str] = []
    env_py = os.environ.get("VJP_ASR_PYTHON", "").strip()
    if env_py:
        candidates.append(env_py)
    candidates.append(os.path.join(DEFAULT_VENV, "bin", "python"))
    for cmd_name in ("mlx_audio.stt.generate", "mlx_whisper"):
        found = shutil.which(cmd_name)
        if found:
            shebang_py = os.path.join(os.path.dirname(found), "python")
            if shebang_py not in candidates:
                candidates.append(shebang_py)
    if sys.executable not in candidates:
        candidates.append(sys.executable)

    seen = set()
    matched: list[dict] = []
    for py in candidates:
        real = os.path.realpath(py) if os.path.exists(py) else py
        if real in seen:
            continue
        seen.add(real)
        info = probe_python_backend(py)
        if info:
            matched.append(info)

    if preferred_engine == "qwen3":
        return next((m for m in matched if m.get("mlx_audio")), None)
    if preferred_engine == "whisper":
        return next((m for m in matched if m.get("mlx_whisper")), None)
    # auto: prefer qwen3 (mlx_audio), fallback to whisper (mlx_whisper)
    return next((m for m in matched if m.get("mlx_audio")), next((m for m in matched if m.get("mlx_whisper")), None))


def install_mlx_audio() -> int:
    uv = shutil.which("uv")
    if not uv:
        print("Error: `uv` is required for automatic isolated installation.", file=sys.stderr)
        print("Install uv first: brew install uv", file=sys.stderr)
        print("Or install manually into a Python 3.12 venv:", file=sys.stderr)
        print(f"  python3.12 -m venv {DEFAULT_VENV}", file=sys.stderr)
        print(f"  {DEFAULT_VENV}/bin/pip install -U mlx-audio", file=sys.stderr)
        return 1

    os.makedirs(os.path.dirname(DEFAULT_VENV), exist_ok=True)
    print(f"Creating isolated Python 3.12 environment at {DEFAULT_VENV} ...")
    subprocess.run([uv, "venv", "--python", "3.12", DEFAULT_VENV], check=True)
    venv_py = os.path.join(DEFAULT_VENV, "bin", "python")
    print("Installing mlx-audio (Qwen3-ASR + Qwen3-ForcedAligner on Apple Silicon MLX) ...")
    subprocess.run([uv, "pip", "install", "--python", venv_py, "-U", "mlx-audio"], check=True)
    print("Installed successfully!")
    print(f"  Python: {venv_py}")
    print("  Note: Models (~2.5 GB total, 8-bit MLX) download automatically on first transcription.")
    return 0


def ensure_wav16_mono(audio_path: str, tmp_dir: str) -> tuple[str, float]:
    """Return a 16kHz mono PCM WAV path and duration in seconds."""
    if audio_path.lower().endswith(".wav"):
        try:
            with wave.open(audio_path, "rb") as wf:
                if wf.getframerate() == 16000 and wf.getnchannels() == 1 and wf.getsampwidth() == 2:
                    return audio_path, wf.getnframes() / float(wf.getframerate())
        except Exception:
            pass
    out_wav = os.path.join(tmp_dir, "input_16k.wav")
    subprocess.run([
        "ffmpeg", "-y", "-v", "error", "-i", audio_path,
        "-vn", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", out_wav
    ], check=True)
    with wave.open(out_wav, "rb") as wf:
        dur = wf.getnframes() / float(wf.getframerate())
    return out_wav, dur


def plan_audio_chunks(duration: float, work_dir: str, max_chunk_sec: float) -> list[tuple[float, float]]:
    """Split long audio at quiet pauses (never mid-word) into chunks <= max_chunk_sec."""
    if duration <= max_chunk_sec + 1.0:
        return [(0.0, round(duration, 3))]

    dbs: list[float] | None = None
    thresh = -38.0
    if work_dir:
        db_path = os.path.join(work_dir, "db_10ms.json")
        meta_path = os.path.join(work_dir, "meta.json")
        if os.path.isfile(db_path):
            try:
                dbs = json.load(open(db_path, encoding="utf-8"))
            except Exception:
                dbs = None
        if os.path.isfile(meta_path):
            try:
                meta = json.load(open(meta_path, encoding="utf-8"))
                thresh = float(meta.get("silence_threshold_db", thresh))
            except Exception:
                pass

    chunks: list[tuple[float, float]] = []
    cur = 0.0
    while cur < duration:
        if duration - cur <= max_chunk_sec:
            chunks.append((round(cur, 3), round(duration, 3)))
            break

        win_lo = cur + max_chunk_sec * 0.55
        win_hi = min(duration - 0.5, cur + max_chunk_sec)
        split_at = win_hi

        if dbs:
            i_lo = max(0, int(win_lo * 100))
            i_hi = min(len(dbs) - 1, int(win_hi * 100))
            # Prefer longest contiguous quiet gap >= 0.25s inside search window
            best_gap = (0, -1)  # (length_frames, midpoint_idx)
            run_start = None
            for i in range(i_lo, i_hi + 1):
                if dbs[i] < thresh and run_start is None:
                    run_start = i
                elif dbs[i] >= thresh and run_start is not None:
                    length = i - run_start
                    if length >= 25 and length > best_gap[0]:
                        best_gap = (length, (run_start + i) // 2)
                    run_start = None
            if run_start is not None:
                length = (i_hi + 1) - run_start
                if length >= 25 and length > best_gap[0]:
                    best_gap = (length, (run_start + i_hi + 1) // 2)

            if best_gap[1] >= 0:
                split_at = best_gap[1] * 0.01
            else:
                # Fallback: quietest 100ms smoothed dip in last 30% of window
                fallback_lo = max(i_lo, int((cur + max_chunk_sec * 0.70) * 100))
                if i_hi > fallback_lo + 10:
                    best_idx = i_hi
                    best_val = 999.0
                    for i in range(fallback_lo, i_hi - 9):
                        avg = sum(dbs[i : i + 10]) / 10.0
                        if avg < best_val:
                            best_val = avg
                            best_idx = i + 5
                    split_at = best_idx * 0.01

        split_at = max(cur + 1.0, min(duration, split_at))
        chunks.append((round(cur, 3), round(split_at, 3)))
        cur = split_at

    return chunks


def slice_wav_chunk(wav16: str, start_sec: float, end_sec: float, out_path: str) -> None:
    with wave.open(wav16, "rb") as src:
        sr = src.getframerate()
        sw = src.getsampwidth()
        ch = src.getnchannels()
        f0 = max(0, int(round(start_sec * sr)))
        f1 = min(src.getnframes(), int(round(end_sec * sr)))
        src.setpos(f0)
        data = src.readframes(max(0, f1 - f0))
    with wave.open(out_path, "wb") as dst:
        dst.setnchannels(ch)
        dst.setsampwidth(sw)
        dst.setframerate(sr)
        dst.writeframes(data)


def normalize_monotonic_words(words: list[dict], duration: float) -> list[dict]:
    out: list[dict] = []
    prev_end = 0.0
    for w in words:
        text = str(w.get("word", "")).strip()
        if not text:
            continue
        s = max(0.0, min(duration, float(w.get("start", 0.0))))
        e = max(s, min(duration, float(w.get("end", s))))
        if s < prev_end - 0.05:
            s = prev_end
            e = max(s, e)
        out.append({"word": text, "start": round(s, 3), "end": round(e, 3)})
        prev_end = max(prev_end, e)
    return out


def needs_space_between(prev_tok: str, next_tok: str) -> bool:
    if not prev_tok or not next_tok:
        return False
    prev_ascii = prev_tok[-1].isascii() and prev_tok[-1].isalnum()
    next_ascii = next_tok[0].isascii() and next_tok[0].isalnum()
    return prev_ascii and next_ascii


def join_tokens(tokens: list[str]) -> str:
    parts: list[str] = []
    for tok in tokens:
        if parts and needs_space_between(parts[-1], tok):
            parts.append(" ")
        parts.append(tok)
    return "".join(parts)


def build_transcript_timeline(
    words: list[dict],
    chunks: list[dict],
    duration: float,
    engine: str,
    asr_model: str,
    aligner_model: str | None,
    elapsed_sec: float,
    pause_split_sec: float = 0.28,
) -> str:
    lines = [
        f"Duration: {duration:.2f}s | Words: {len(words)} | Engine: {engine} ({asr_model}"
        + (f" + {aligner_model}" if aligner_model else "")
        + f") | Elapsed: {elapsed_sec:.2f}s",
        "-" * 72,
    ]
    if not words:
        for ch in chunks:
            if ch["text"].strip():
                lines.append(f"[{ch['start']:6.2f}s -> {ch['end']:6.2f}s] {ch['text'].strip()}")
        return "\n".join(lines) + "\n"

    utterances: list[tuple[float, float, list[str]]] = []
    cur_start = words[0]["start"]
    cur_end = words[0]["end"]
    cur_tokens = [words[0]["word"]]

    for w in words[1:]:
        gap = w["start"] - cur_end
        cur_dur = cur_end - cur_start
        prev_ends_sent = cur_tokens[-1][-1] in SENTENCE_END_CHARS
        if gap >= pause_split_sec or (prev_ends_sent and gap >= 0.10) or cur_dur >= 15.0:
            utterances.append((cur_start, cur_end, cur_tokens))
            cur_start = w["start"]
            cur_tokens = [w["word"]]
        else:
            cur_tokens.append(w["word"])
        cur_end = w["end"]
    utterances.append((cur_start, cur_end, cur_tokens))

    prev_end = 0.0
    for s, e, toks in utterances:
        if s - prev_end >= pause_split_sec:
            lines.append(f"  --- PAUSE {s - prev_end:.2f}s ({prev_end:.2f}s -> {s:.2f}s) ---")
        lines.append(f"[{s:6.2f}s -> {e:6.2f}s] {join_tokens(toks)}")
        prev_end = e
    if duration - prev_end >= 0.40:
        lines.append(f"  --- PAUSE {duration - prev_end:.2f}s ({prev_end:.2f}s -> {duration:.2f}s) ---")
    return "\n".join(lines) + "\n"


def map_lang_arg(language: object, engine: str) -> str | None:
    if isinstance(language, (list, tuple)):
        language = language[0] if language else None
    if not language:
        return None
    lang_str = str(language).strip()
    if not lang_str or lang_str.lower() == "auto":
        return None
    if engine == "qwen3":
        aliases = {
            "zh": "Chinese", "zh-cn": "Chinese", "chinese": "Chinese", "mandarin": "Chinese",
            "en": "English", "english": "English",
            "ja": "Japanese", "japanese": "Japanese",
            "ko": "Korean", "korean": "Korean",
        }
        return aliases.get(lang_str.lower(), lang_str)
    aliases_w = {
        "chinese": "zh", "mandarin": "zh", "zh-cn": "zh",
        "english": "en", "japanese": "ja", "korean": "ko",
    }
    return aliases_w.get(lang_str.lower(), lang_str)


def run_qwen3_worker(
    chunk_items: list[tuple[float, float, str]],
    asr_model_id: str,
    aligner_model_id: str,
    language: str,
    no_align: bool,
) -> tuple[list[dict], list[dict], str]:
    import gc
    from mlx_audio.stt.utils import load_model

    lang_param = map_lang_arg(language, "qwen3")
    print(f"Loading Qwen3-ASR model: {asr_model_id} ...", flush=True)
    asr = load_model(asr_model_id)

    chunks_out: list[dict] = []
    detected_lang = lang_param or "Chinese"
    for idx, (s, e, wav_path) in enumerate(chunk_items, 1):
        res = asr.generate(wav_path, language=lang_param)
        txt = (getattr(res, "text", "") or "").strip()
        res_lang_raw = getattr(res, "language", None)
        if isinstance(res_lang_raw, (list, tuple)):
            res_lang = str(res_lang_raw[0]) if res_lang_raw else None
        else:
            res_lang = str(res_lang_raw) if res_lang_raw else None
        if not lang_param and res_lang:
            detected_lang = res_lang
        chunks_out.append({"start": round(s, 3), "end": round(e, 3), "text": txt, "language": res_lang or detected_lang})
        print(f"  [ASR {idx}/{len(chunk_items)}] {s:.2f}s-{e:.2f}s ({len(txt)} chars)", flush=True)

    # Release ASR weights before loading aligner to keep unified memory footprint tiny
    del asr
    gc.collect()
    try:
        import mlx.core as mx
        mx.clear_cache()
    except Exception:
        pass

    words_out: list[dict] = []
    if not no_align:
        print(f"Loading Qwen3-ForcedAligner model: {aligner_model_id} ...", flush=True)
        aligner = load_model(aligner_model_id)
        for idx, ((s, e, wav_path), ch) in enumerate(zip(chunk_items, chunks_out), 1):
            if not ch["text"]:
                continue
            align_lang = map_lang_arg(ch.get("language") or detected_lang, "qwen3") or "Chinese"
            aligned = aligner.generate(wav_path, text=ch["text"], language=align_lang)
            items = getattr(aligned, "items", None) or []
            for it in items:
                tok = str(getattr(it, "text", "")).strip()
                st = float(getattr(it, "start_time", 0.0)) + s
                en = float(getattr(it, "end_time", st)) + s
                if tok:
                    words_out.append({"word": tok, "start": round(st, 3), "end": round(en, 3)})
            print(f"  [ALIGN {idx}/{len(chunk_items)}] {len(items)} tokens", flush=True)
        del aligner
        gc.collect()

    return chunks_out, words_out, detected_lang


def run_whisper_worker(
    chunk_items: list[tuple[float, float, str]],
    whisper_model_id: str,
    language: str,
) -> tuple[list[dict], list[dict], str]:
    import mlx_whisper

    lang_param = map_lang_arg(language, "whisper")
    chunks_out: list[dict] = []
    words_out: list[dict] = []
    detected_lang = lang_param or "auto"

    for idx, (s, e, wav_path) in enumerate(chunk_items, 1):
        kwargs = {"path_or_hf_repo": whisper_model_id, "word_timestamps": True}
        if lang_param:
            kwargs["language"] = lang_param
        res = mlx_whisper.transcribe(wav_path, **kwargs)
        txt = (res.get("text") or "").strip()
        if not lang_param and res.get("language"):
            detected_lang = str(res["language"])
        chunks_out.append({"start": round(s, 3), "end": round(e, 3), "text": txt})
        for seg in res.get("segments", []):
            for w in seg.get("words", []):
                tok = str(w.get("word", "")).strip()
                if tok:
                    words_out.append({
                        "word": tok,
                        "start": round(float(w["start"]) + s, 3),
                        "end": round(float(w["end"]) + s, 3),
                    })
        print(f"  [WHISPER {idx}/{len(chunk_items)}] {s:.2f}s-{e:.2f}s ({len(txt)} chars)", flush=True)

    return chunks_out, words_out, detected_lang


def run_worker(args: argparse.Namespace) -> int:
    t0 = time.time()
    out_dir = args.out_dir or os.path.dirname(os.path.abspath(args.audio_path))
    os.makedirs(out_dir, exist_ok=True)

    engine = args.engine
    if engine == "auto":
        import importlib.util
        engine = "qwen3" if importlib.util.find_spec("mlx_audio") is not None else "whisper"

    tmp_dir = tempfile.mkdtemp(prefix="vjp_asr_")
    try:
        wav16, duration = ensure_wav16_mono(args.audio_path, tmp_dir)
        chunk_bounds = plan_audio_chunks(duration, args.work_dir, args.max_chunk_sec)
        chunk_items: list[tuple[float, float, str]] = []
        if len(chunk_bounds) == 1:
            chunk_items.append((chunk_bounds[0][0], chunk_bounds[0][1], wav16))
        else:
            for idx, (s, e) in enumerate(chunk_bounds, 1):
                cpath = os.path.join(tmp_dir, f"chunk_{idx:03d}.wav")
                slice_wav_chunk(wav16, s, e, cpath)
                chunk_items.append((s, e, cpath))
            print(f"Silence-split {duration:.2f}s into {len(chunk_items)} chunks (<= {args.max_chunk_sec:.0f}s each)", flush=True)

        if engine == "qwen3":
            chunks_out, raw_words, det_lang = run_qwen3_worker(
                chunk_items, args.asr_model, args.aligner_model, args.language, args.no_align
            )
            used_asr = args.asr_model
            used_aligner = None if args.no_align else args.aligner_model
        else:
            chunks_out, raw_words, det_lang = run_whisper_worker(
                chunk_items, args.whisper_model, args.language
            )
            used_asr = args.whisper_model
            used_aligner = "native"

        words = normalize_monotonic_words(raw_words, duration)
        full_text = join_tokens([c["text"] for c in chunks_out if c["text"]])
        elapsed = round(time.time() - t0, 2)

        payload = {
            "engine": engine,
            "asr_model": used_asr,
            "aligner_model": used_aligner,
            "language": det_lang,
            "duration_sec": round(duration, 3),
            "elapsed_sec": elapsed,
            "full_text": full_text,
            "chunks": [{"start": c["start"], "end": c["end"], "text": c["text"]} for c in chunks_out],
            "words": words,
        }
        words_json = os.path.join(out_dir, "transcript_words.json")
        with open(words_json, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

        timeline_txt = build_transcript_timeline(
            words, payload["chunks"], duration, engine, used_asr, used_aligner, elapsed
        )
        timeline_path = os.path.join(out_dir, "transcript_timeline.txt")
        with open(timeline_path, "w", encoding="utf-8") as f:
            f.write(timeline_txt)

        print(f"ASR complete in {elapsed:.2f}s ({len(words)} words, {len(chunks_out)} chunks)")
        print(f"  Words JSON: {words_json}")
        print(f"  Timeline:   {timeline_path}")
        return 0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="Optional local Apple Silicon MLX ASR & word-level aligner.")
    ap.add_argument("audio_path", nargs="?", default="", help="Input audio/video file (16kHz mono WAV ideal)")
    ap.add_argument("--out-dir", default="", help="Output directory (defaults to audio file directory)")
    ap.add_argument("--work-dir", default="", help="Optional analyze.py work_dir for silence-aware chunking")
    ap.add_argument("--engine", choices=["auto", "qwen3", "whisper"], default="auto", help="ASR backend (default: auto -> qwen3 via mlx-audio)")
    ap.add_argument("--language", default="Chinese", help='Language hint (default: "Chinese"; also "English", "auto")')
    ap.add_argument("--asr-model", default=DEFAULT_QWEN_ASR, help="HuggingFace MLX Qwen3-ASR repo")
    ap.add_argument("--aligner-model", default=DEFAULT_QWEN_ALIGNER, help="HuggingFace MLX Qwen3-ForcedAligner repo")
    ap.add_argument("--whisper-model", default=DEFAULT_WHISPER_MODEL, help="HuggingFace MLX Whisper repo")
    ap.add_argument("--max-chunk-sec", type=float, default=120.0, help="Max chunk seconds for silence-boundary split (default: 120)")
    ap.add_argument("--no-align", action="store_true", help="Skip Qwen3-ForcedAligner word alignment")
    ap.add_argument("--check", action="store_true", help="Probe installed MLX ASR backend and exit 0/1")
    ap.add_argument("--install", action="store_true", help="Install isolated mlx-audio venv via uv")
    ap.add_argument("--_worker", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.install:
        return install_mlx_audio()

    if args._worker:
        if not args.audio_path:
            ap.error("audio_path is required")
        return run_worker(args)

    backend = find_asr_backend(args.engine)
    if args.check:
        if backend:
            backend["tier"] = "tier1:qwen3" if backend.get("mlx_audio") else "tier2:whisper"
            print(json.dumps(backend))
            return 0
        print(json.dumps({"available": False}))
        return 1

    if not args.audio_path:
        ap.error("audio_path is required unless --check or --install is used.")

    def _run_with_backend(b_info: dict, engine_name: str) -> int:
        cmd = [
            b_info["python"], os.path.abspath(__file__), args.audio_path,
            "--_worker",
            "--engine", engine_name,
            "--language", args.language,
            "--asr-model", args.asr_model,
            "--aligner-model", args.aligner_model,
            "--whisper-model", args.whisper_model,
            "--max-chunk-sec", str(args.max_chunk_sec),
        ]
        if args.out_dir:
            cmd += ["--out-dir", args.out_dir]
        if args.work_dir:
            cmd += ["--work-dir", args.work_dir]
        if args.no_align:
            cmd.append("--no-align")
        return subprocess.run(cmd).returncode

    if args.engine == "auto":
        # Best-quality-first cascade: Tier 1 (Qwen3-ASR + ForcedAligner) -> Tier 2 (mlx-whisper)
        qwen_backend = find_asr_backend("qwen3")
        if qwen_backend:
            rc = _run_with_backend(qwen_backend, "qwen3")
            if rc == 0:
                return 0
            print(f"[ASR Fallback] Tier 1 (Qwen3-ASR) exited {rc}; trying Tier 2 (mlx-whisper)...", file=sys.stderr)
        whisper_backend = find_asr_backend("whisper")
        if whisper_backend:
            if not qwen_backend:
                print("[ASR Fallback] Tier 1 (Qwen3-ASR) not installed; falling back to Tier 2 (mlx-whisper)...", file=sys.stderr)
            return _run_with_backend(whisper_backend, "whisper")
        if qwen_backend:
            return rc
        print(f"No local MLX ASR backend found for engine='{args.engine}'.", file=sys.stderr)
        print(f'Run one-time setup: python3 "{os.path.abspath(__file__)}" --install', file=sys.stderr)
        return 2

    if not backend:
        print(f"No local MLX ASR backend found for engine='{args.engine}'.", file=sys.stderr)
        print(f'Run one-time setup: python3 "{os.path.abspath(__file__)}" --install', file=sys.stderr)
        return 2

    return _run_with_backend(backend, args.engine)


if __name__ == "__main__":
    raise SystemExit(main())
