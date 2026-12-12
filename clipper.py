#!/usr/bin/env python3
"""
Stream Clipper Pro
------------------
Automated highlight detection & 9:16 editing pipeline for YouTube, Twitch,
and Kick VODs & Live Streams.

Modes (--mode):
- gaming  : Full 9:16 split-screen — Top 40% Gamer Facecam (multi-frame corner
            face detection + sharpening), Bottom 60% Gameplay, Middle Captions.
- irl     : 9:16 black canvas with centered 4:5 video, upper Hook, lower captions.
- podcast : 9:16 black canvas with centered 4:5 video, upper Hook, speech-focused scoring.
"""

import argparse
import json
import math
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont


# ---------------------------------------------------------------------------
# Constants & Scoring Dictionaries
# ---------------------------------------------------------------------------

HYPE_CHAT_WORDS = {
    "kekw", "lul", "lulw", "omegalul", "pog", "poggers", "pogchamp",
    "w", "www", "l", "clip", "clip it", "omg", "wtf", "no way", "bro",
    "bruh", "haha", "hahaha", "lmao", "lmfao", "rofl", "dead", "crying",
    "insane", "crazy", "rage", "mad", "angry", "rip", "f", "gg", "sheesh",
    "ayo", "sus", "cap", "cooked", "cinema", "peak", "goat"
}

EMOTION_SPEECH_WORDS = {
    "what", "why", "how", "no", "stop", "bro", "dude", "man", "wait",
    "omg", "oh my god", "holy", "hell", "damn", "crazy", "insane",
    "funny", "laugh", "hate", "love", "kill", "dead", "die", "win",
    "lose", "rigged", "scam", "trash", "idiot", "stupid", "shut up",
    "actually", "literally", "never", "always", "impossible", "unreal"
}

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_release_created_lock = threading.Lock()
_release_created = False


def run_cmd(cmd: List[str], check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    """Run a subprocess command cleanly."""
    return subprocess.run(
        cmd,
        check=check,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )


def get_video_fps(video_path: Path) -> int:
    """Detect source video FPS via ffprobe, clamped between 24 and 60."""
    try:
        res = run_cmd(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=r_frame_rate",
                "-of", "csv=p=0",
                str(video_path),
            ],
            check=True,
            capture=True,
        )
        rate_str = res.stdout.strip().splitlines()[0]
        if "/" in rate_str:
            num, den = rate_str.split("/", 1)
            fps = float(num) / max(1.0, float(den))
        else:
            fps = float(rate_str)
        return max(24, min(60, int(round(fps))))
    except Exception:
        return 30


def upload_clip_to_gh_release(clip_path: Path, release_tag: str) -> None:
    """
    Immediately upload a finished clip to a GitHub Release using `gh` CLI
    so clips are preserved even if a long live workflow is later cancelled.
    """
    global _release_created
    if not release_tag or not shutil.which("gh"):
        return

    with _release_created_lock:
        if not _release_created:
            subprocess.run(
                [
                    "gh", "release", "create", release_tag,
                    "--title", f"Stream Clips ({release_tag})",
                    "--notes", "Auto-generated clips from Stream Clipper Pro.",
                ],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _release_created = True

    res = subprocess.run(
        ["gh", "release", "upload", release_tag, str(clip_path), "--clobber"],
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if res.returncode == 0:
        print(f"      [uploaded] {clip_path.name} -> GitHub Release '{release_tag}'")
    else:
        print(f"      [warn] Could not upload {clip_path.name} to Release: {res.stderr.strip()}")


def parse_timestamp_to_seconds(ts: str) -> Optional[float]:
    """Parse 'HH:MM:SS', 'MM:SS', or '1234' into seconds."""
    ts = ts.strip()
    if not ts:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", ts):
        return float(ts)
    parts = ts.split(":")
    if len(parts) == 2:
        m, s = parts
        return float(m) * 60 + float(s)
    if len(parts) == 3:
        h, m, s = parts
        return float(h) * 3600 + float(m) * 60 + float(s)
    raise ValueError(f"Invalid timestamp format: '{ts}'. Use HH:MM:SS, MM:SS, or seconds.")


def format_seconds_hms(sec: float) -> str:
    """Format seconds as HH:MM:SS for yt-dlp --download-sections."""
    sec = max(0, int(sec))
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def build_ytdlp_auth_args(
    cookies_file: Optional[str] = None,
    cookies_from_browser: Optional[str] = None,
    player_client: Optional[str] = None,
    use_cookies: bool = True,
) -> List[str]:
    """Build yt-dlp anti-bot, JS runtime (node/deno), and authentication flags."""
    args = [
        "--user-agent", DEFAULT_USER_AGENT,
        "--sleep-requests", "1",
        "--retries", "5",
        "--fragment-retries", "5",
        "--remote-components", "ejs:github",
    ]
    if shutil.which("deno"):
        args.extend(["--js-runtimes", "deno"])
    elif shutil.which("node"):
        args.extend(["--js-runtimes", "node"])

    if use_cookies:
        if cookies_file and os.path.exists(cookies_file):
            args.extend(["--cookies", cookies_file])
        elif cookies_from_browser:
            args.extend(["--cookies-from-browser", cookies_from_browser])

    if player_client:
        args.extend(["--extractor-args", f"youtube:player_client={player_client}"])
    return args


def find_bold_font() -> Optional[str]:
    """Locate a clean bold sans-serif TTF font on Linux/Colab/Termux/macOS."""
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        "/system/fonts/Roboto-Bold.ttf",
        "/Library/Fonts/Arial Bold.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    if shutil.which("fc-list"):
        try:
            res = run_cmd(["fc-list", ":style=Bold", "file"], check=False, capture=True)
            for line in res.stdout.splitlines():
                p = line.split(":")[0].strip()
                if p.endswith(".ttf") and os.path.exists(p):
                    return p
        except Exception:
            pass
    return None


# ---------------------------------------------------------------------------
# Step 1: Download Stream VOD (Full or Section) & Chat
# ---------------------------------------------------------------------------

def download_stream(
    url: str,
    work_dir: Path,
    max_height: int = 1080,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    cookies_file: Optional[str] = None,
    cookies_from_browser: Optional[str] = None,
) -> Tuple[Path, str, float]:
    """
    Download stream VOD (or specific time range) at highest quality up to max_height
    using yt-dlp with automatic YouTube anti-bot + JS runtime fallbacks.
    """
    out_template = str(work_dir / "source_vod.%(ext)s")
    # Allow best codec (VP9/H264/HEVC) up to max_height so we don't drop to 720p
    fmt = (
        f"bestvideo[height<={max_height}]+bestaudio/"
        f"best[height<={max_height}]/best"
    )

    start_sec = parse_timestamp_to_seconds(start_time) if start_time else None
    end_sec = parse_timestamp_to_seconds(end_time) if end_time else None
    section_args: List[str] = []
    if start_sec is not None or end_sec is not None:
        s_str = format_seconds_hms(start_sec or 0.0)
        e_str = format_seconds_hms(end_sec) if end_sec is not None else "inf"
        section_args = ["--download-sections", f"*{s_str}-{e_str}", "--force-keyframes-at-cuts"]
        print(f"[1/5] Downloading selected section ({s_str} -> {e_str}) from: {url}")
    else:
        print(f"[1/5] Downloading stream from: {url}")

    has_cookies = bool((cookies_file and os.path.exists(cookies_file)) or cookies_from_browser)
    strategies: List[Tuple[Optional[str], bool]] = (
        [(None, True), ("web,mweb", True), ("tv_embedded,android_vr", False), ("ios", False)]
        if has_cookies
        else [(None, False), ("tv_embedded,android_vr", False), ("ios,web", False)]
    )
    last_err = None

    for idx, (client, use_ck) in enumerate(strategies):
        for old in work_dir.glob("source_vod.*"):
            old.unlink(missing_ok=True)

        auth_args = build_ytdlp_auth_args(
            cookies_file, cookies_from_browser, player_client=client, use_cookies=use_ck
        )
        cmd = [
            "yt-dlp",
            "--no-playlist",
            "-f", fmt,
            "--merge-output-format", "mp4",
            *section_args,
            *auth_args,
            "-o", out_template,
            "--print", "after_move:filepath",
            "--print", "title",
            url,
        ]
        try:
            res = run_cmd(cmd, check=True, capture=True)
            lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
            title = lines[0] if len(lines) >= 2 else "Stream Highlight"
            video_path = Path(lines[-1])
            if not video_path.exists():
                mp4s = list(work_dir.glob("source_vod.*"))
                if not mp4s:
                    raise FileNotFoundError("yt-dlp finished but no video file was found.")
                video_path = mp4s[0]
            print(f"      Downloaded: {video_path.name} | Title: {title}")
            return video_path, title, float(start_sec or 0.0)
        except subprocess.CalledProcessError as exc:
            last_err = exc.stderr or str(exc)
            if idx < len(strategies) - 1:
                print(f"      [retry] Attempt {idx + 1} failed, trying fallback client...")
                time.sleep(2)

    raise RuntimeError(
        f"yt-dlp failed after all anti-bot fallbacks. "
        f"Tip: Export fresh cookies from an Incognito window (youtube.com/robots.txt).\nDetails: {last_err}"
    )


def download_chat_timestamps(
    url: str,
    work_dir: Path,
    offset_sec: float = 0.0,
    max_duration_sec: Optional[float] = None,
) -> List[Tuple[float, str]]:
    """
    Attempt to download chat replay (YouTube, Twitch, Kick) via chat-downloader.
    Adjusts timestamps by -offset_sec when a VOD section was downloaded.
    """
    chat_json = work_dir / "chat.json"
    if not shutil.which("chat_downloader"):
        print("      [info] chat_downloader not found; skipping chat excitement analysis.")
        return []

    print("[2/5] Fetching stream chat replay for excitement spikes...")
    try:
        subprocess.run(
            ["chat_downloader", url, "--output", str(chat_json), "--quiet"],
            check=True,
            timeout=180,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        print(f"      [info] Chat replay unavailable ({exc}); continuing with audio + speech signals.")
        return []

    if not chat_json.exists():
        return []

    messages: List[Tuple[float, str]] = []
    try:
        with open(chat_json, "r", encoding="utf-8") as f:
            data = json.load(f)
        for item in data:
            ts = item.get("time_in_seconds")
            msg = item.get("message", "")
            if ts is not None:
                rel_ts = float(ts) - offset_sec
                if rel_ts >= 0 and (max_duration_sec is None or rel_ts <= max_duration_sec):
                    messages.append((rel_ts, str(msg)))
    except Exception:
        return []

    print(f"      Loaded {len(messages)} chat messages in selected range.")
    return messages


# ---------------------------------------------------------------------------
# Step 2: Audio Extraction & Loudness/Energy Analysis
# ---------------------------------------------------------------------------

def extract_audio_wav(video_path: Path, wav_path: Path) -> float:
    """Extract 16kHz mono PCM WAV for fast analysis + Whisper. Returns duration in sec."""
    run_cmd([
        "ffmpeg", "-y",
        "-fflags", "+genpts+discardcorrupt",
        "-err_detect", "ignore_err",
        "-i", str(video_path),
        "-vn", "-ac", "1", "-ar", "16000", "-acodec", "pcm_s16le",
        str(wav_path),
        "-loglevel", "error",
    ])
    with wave.open(str(wav_path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
        return frames / float(rate)


def compute_audio_energy_per_sec(wav_path: Path, total_secs: int) -> np.ndarray:
    """Compute normalized z-score of 1-second RMS audio energy."""
    energies = np.zeros(total_secs, dtype=np.float32)
    with wave.open(str(wav_path), "rb") as wf:
        rate = wf.getframerate()
        for sec in range(total_secs):
            raw = wf.readframes(rate)
            if not raw:
                break
            samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
            if samples.size > 0:
                energies[sec] = float(np.sqrt(np.mean(samples ** 2)))

    mean = float(np.mean(energies))
    std = float(np.std(energies)) + 1e-6
    return np.clip((energies - mean) / std, -2.0, 6.0)


def compute_chat_score_per_sec(messages: List[Tuple[float, str]], total_secs: int) -> Optional[np.ndarray]:
    """Compute normalized z-score of chat velocity + hype emote/keyword density."""
    if not messages:
        return None
    raw_scores = np.zeros(total_secs, dtype=np.float32)
    for ts, msg in messages:
        idx = int(ts)
        if 0 <= idx < total_secs:
            lower = msg.lower()
            weight = 1.0
            if any(w in lower for w in HYPE_CHAT_WORDS):
                weight += 1.5
            if "!" in msg or "?" in msg or (msg.isupper() and len(msg) >= 4):
                weight += 0.5
            raw_scores[idx] += weight

    kernel = np.ones(5, dtype=np.float32) / 5.0
    smoothed = np.convolve(raw_scores, kernel, mode="same")
    shifted = np.roll(smoothed, -2)
    shifted[-2:] = 0.0

    mean = float(np.mean(shifted))
    std = float(np.std(shifted)) + 1e-6
    return np.clip((shifted - mean) / std, -2.0, 6.0)


# ---------------------------------------------------------------------------
# Step 3: Fast Smart Transcription & Speech Excitement Analysis
# ---------------------------------------------------------------------------

def get_whisper_device() -> Tuple[str, str]:
    device = "cpu"
    compute_type = "int8"
    try:
        import torch
        if torch.cuda.is_available():
            device = "cuda"
            compute_type = "float16"
    except ImportError:
        pass
    return device, compute_type


def transcribe_wav_segment(
    model,
    wav_path: Path,
    offset_sec: float = 0.0,
) -> List[Dict]:
    """Run faster-whisper on a WAV file and shift timestamps by offset_sec."""
    segments_gen, _ = model.transcribe(
        str(wav_path),
        word_timestamps=True,
        vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=400),
    )
    segments: List[Dict] = []
    for seg in segments_gen:
        words = []
        if seg.words:
            for w in seg.words:
                words.append({
                    "start": float(w.start) + offset_sec,
                    "end": float(w.end) + offset_sec,
                    "word": w.word.strip(),
                })
        segments.append({
            "start": float(seg.start) + offset_sec,
            "end": float(seg.end) + offset_sec,
            "text": seg.text.strip(),
            "words": words,
        })
    return segments


def transcribe_audio_smart(
    wav_path: Path,
    total_secs: int,
    candidates: List[Tuple[float, float, float]],
    work_dir: Path,
    model_size: str = "auto",
) -> List[Dict]:
    """
    On GPU or short videos (<=20 min), transcribe the full audio.
    On CPU for long VODs (>20 min), transcribe ONLY the candidate highlight windows
    so a 3-hour stream finishes in minutes instead of an hour.
    """
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        print("      [warn] faster-whisper not installed; skipping transcription & captions.")
        return []

    device, compute_type = get_whisper_device()
    if model_size == "auto":
        model_size = "small" if device == "cuda" else "base"

    model = WhisperModel(model_size, device=device, compute_type=compute_type)

    if device == "cuda" or total_secs <= 1200:
        print(f"      Transcribing full audio ({model_size} on {device})...")
        return transcribe_wav_segment(model, wav_path, offset_sec=0.0)

    print(f"      Fast CPU mode: transcribing {len(candidates)} candidate windows ({model_size})...")
    all_segments: List[Dict] = []
    for idx, (s_sec, e_sec, _) in enumerate(candidates):
        pad_start = max(0.0, s_sec - 4.0)
        pad_dur = max(5.0, (e_sec - pad_start) + 2.0)
        sub_wav = work_dir / f"cand_{idx}.wav"
        run_cmd([
            "ffmpeg", "-y",
            "-ss", f"{pad_start:.2f}",
            "-t", f"{pad_dur:.2f}",
            "-i", str(wav_path),
            "-acodec", "copy",
            str(sub_wav),
            "-loglevel", "error",
        ])
        all_segments.extend(transcribe_wav_segment(model, sub_wav, offset_sec=pad_start))
        sub_wav.unlink(missing_ok=True)
    return all_segments


def compute_speech_score_per_sec(segments: List[Dict], total_secs: int) -> np.ndarray:
    """Score each second based on emotion keywords, exclamations, and speech pace."""
    scores = np.zeros(total_secs, dtype=np.float32)
    if not segments:
        return scores

    for seg in segments:
        s = max(0, int(seg["start"]))
        e = min(total_secs, int(math.ceil(seg["end"])))
        text = seg["text"].lower()
        dur = max(0.5, seg["end"] - seg["start"])
        word_count = max(1, len(seg["words"]) or len(text.split()))
        wps = word_count / dur

        seg_score = 0.0
        if wps > 3.2:
            seg_score += 1.0
        if "!" in seg["text"] or "?" in seg["text"]:
            seg_score += 0.8
        for kw in EMOTION_SPEECH_WORDS:
            if kw in text:
                seg_score += 0.7

        if s < e:
            scores[s:e] += seg_score

    mean = float(np.mean(scores))
    std = float(np.std(scores)) + 1e-6
    return np.clip((scores - mean) / std, -2.0, 6.0)


# ---------------------------------------------------------------------------
# Step 4: Highlight Selection & Hook Extraction
# ---------------------------------------------------------------------------

def select_highlights(
    audio_z: np.ndarray,
    speech_z: Optional[np.ndarray],
    chat_z: Optional[np.ndarray],
    num_clips: int,
    clip_length: int,
    segments: List[Dict],
    mode: str = "irl",
) -> List[Tuple[float, float, float]]:
    """Combine signals with mode-specific weights, smooth over clip_length, and pick top moments."""
    total_secs = len(audio_z)
    if total_secs <= clip_length:
        return [(0.0, float(total_secs), 1.0)]

    sp = speech_z if speech_z is not None else np.zeros_like(audio_z)
    if mode == "podcast":
        if chat_z is not None:
            combined = 0.30 * audio_z + 0.25 * chat_z + 0.45 * sp
        else:
            combined = 0.40 * audio_z + 0.60 * sp
    elif mode == "gaming":
        if chat_z is not None:
            combined = 0.50 * audio_z + 0.35 * chat_z + 0.15 * sp
        else:
            combined = 0.70 * audio_z + 0.30 * sp
    else:
        if chat_z is not None:
            combined = 0.45 * audio_z + 0.35 * chat_z + 0.20 * sp
        else:
            combined = 0.65 * audio_z + 0.35 * sp

    win = max(5, min(clip_length, total_secs))
    kernel = np.ones(win, dtype=np.float32) / float(win)
    window_scores = np.convolve(combined, kernel, mode="valid")

    ranked_starts = np.argsort(window_scores)[::-1]
    selected: List[Tuple[float, float, float]] = []

    for start_idx in ranked_starts:
        if len(selected) >= num_clips:
            break
        start_s = float(start_idx)
        end_s = min(float(total_secs), start_s + clip_length)

        if any(not (end_s <= s - 5 or start_s >= e + 5) for s, e, _ in selected):
            continue

        best_start = start_s
        for seg in segments:
            if abs(seg["start"] - start_s) <= 3.0:
                best_start = max(0.0, seg["start"] - 0.25)
                break
        best_end = min(float(total_secs), best_start + clip_length)
        selected.append((best_start, best_end, float(window_scores[start_idx])))

    selected.sort(key=lambda x: x[0])
    return selected


def clean_title_for_hook(title: str) -> str:
    """Strip [!DROPS] / | tags from stream titles for cleaner fallback hooks."""
    cleaned = re.sub(r"\[[^\]]*\]|\([^\)]*\)", "", title)
    cleaned = cleaned.split("|")[0].strip()
    words = cleaned.split()[:8]
    return " ".join(words) or "STREAM HIGHLIGHT"


def build_hook_text(segments: List[Dict], start_s: float, end_s: float, fallback_title: str) -> str:
    """Pick the most engaging 5-9 word phrase from the clip to use as the top hook."""
    candidates: List[Tuple[float, str]] = []
    for seg in segments:
        if seg["start"] >= start_s and seg["end"] <= end_s:
            txt = seg["text"].strip()
            words = txt.split()
            if 3 <= len(words) <= 10:
                score = 0.0
                if "!" in txt or "?" in txt:
                    score += 2.0
                lower = txt.lower()
                score += sum(1.0 for kw in EMOTION_SPEECH_WORDS if kw in lower)
                candidates.append((score, txt))

    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        hook = candidates[0][1]
    else:
        hook = clean_title_for_hook(fallback_title)

    hook = re.sub(r"\s+", " ", hook).strip().upper()
    if len(hook) > 64:
        hook = hook[:61].rsplit(" ", 1)[0] + "..."
    return hook


# ---------------------------------------------------------------------------
# Step 5: Multi-Frame Corner Facecam Detection (Gaming) + Hook + Captions
# ---------------------------------------------------------------------------

def detect_facecam_region(
    video_path: Path,
    clip_start: float,
    clip_dur: float,
) -> Tuple[str, Optional[Tuple[float, float]]]:
    """
    Scan 5 frames across the clip and inspect each of the 4 corners (upscaled 2x)
    using OpenCV Haar Cascades (frontal + profile) to reliably locate the
    gamer's facecam and its normalized center (cx_norm, cy_norm).
    """
    try:
        import cv2

        cascade_cls = getattr(cv2, "CascadeClassifier", None) or getattr(
            getattr(cv2, "objdetect", None), "CascadeClassifier", None
        )
        if cascade_cls is None or not hasattr(cv2, "data") or not hasattr(cv2, "VideoCapture"):
            return "bottom-left", None

        frontal_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        profile_path = cv2.data.haarcascades + "haarcascade_profileface.xml"
        frontal = cascade_cls(frontal_path)
        profile = cascade_cls(profile_path)
        if frontal.empty():
            return "bottom-left", None

        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            return "bottom-left", None

        votes: Dict[str, List[Tuple[float, float]]] = {
            "top-left": [], "top-right": [], "bottom-left": [], "bottom-right": []
        }

        for frac in (0.15, 0.35, 0.55, 0.75, 0.90):
            t_ms = (clip_start + clip_dur * frac) * 1000.0
            cap.set(cv2.CAP_PROP_POS_MSEC, t_ms)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue

            fh, fw = frame.shape[:2]
            cw = int(fw * 0.42)
            ch = int(fh * 0.42)
            corners = {
                "top-left": (0, 0),
                "top-right": (fw - cw, 0),
                "bottom-left": (0, fh - ch),
                "bottom-right": (fw - cw, fh - ch),
            }

            for cname, (ox, oy) in corners.items():
                roi = frame[oy : oy + ch, ox : ox + cw]
                gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
                gray = cv2.equalizeHist(gray)
                # Upscale 2x so small corner webcams are easily detected
                up = cv2.resize(gray, (0, 0), fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
                faces = frontal.detectMultiScale(up, scaleFactor=1.1, minNeighbors=4, minSize=(48, 48))
                if len(faces) == 0 and not profile.empty():
                    faces = profile.detectMultiScale(up, scaleFactor=1.1, minNeighbors=4, minSize=(48, 48))

                if len(faces) > 0:
                    x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
                    cx_abs = ox + (x + w / 2.0) / 2.0
                    cy_abs = oy + (y + h / 2.0) / 2.0
                    votes[cname].append((cx_abs / fw, cy_abs / fh))

        cap.release()

        best_corner = max(votes.keys(), key=lambda k: len(votes[k]))
        if votes[best_corner]:
            pts = votes[best_corner]
            avg_x = sum(p[0] for p in pts) / len(pts)
            avg_y = sum(p[1] for p in pts) / len(pts)
            print(f"      [facecam] Detected in {best_corner} ({len(pts)}/5 frames)")
            return best_corner, (avg_x, avg_y)

        return "bottom-left", None
    except Exception as exc:
        print(f"      [info] Auto facecam detection skipped ({exc}); using bottom-left.")
        return "bottom-left", None


def get_facecam_crop_expr(
    corner: str,
    center_norm: Optional[Tuple[float, float]] = None,
) -> str:
    """
    Return ffmpeg crop expression for a 1080:768 (~1.40625:1) facecam box.
    If center_norm is provided from face detection, centers the box on the face.
    """
    cw = "trunc(ih*0.32*1.40625/2)*2"
    ch = "trunc(ih*0.32/2)*2"

    if center_norm is not None:
        cx_n, cy_n = center_norm
        x_expr = f"max(0,min(iw-{cw},trunc(iw*{cx_n:.4f}-{cw}/2)))"
        y_expr = f"max(0,min(ih-{ch},trunc(ih*{cy_n:.4f}-{ch}/2)))"
        return f"crop={cw}:{ch}:{x_expr}:{y_expr}"

    pad_x = "trunc(iw*0.015)"
    pad_y = "trunc(ih*0.02)"
    if corner == "top-left":
        return f"crop={cw}:{ch}:{pad_x}:{pad_y}"
    if corner == "top-right":
        return f"crop={cw}:{ch}:iw-{cw}-{pad_x}:{pad_y}"
    if corner == "bottom-left":
        return f"crop={cw}:{ch}:{pad_x}:ih-{ch}-{pad_y}"
    return f"crop={cw}:{ch}:iw-{cw}-{pad_x}:ih-{ch}-{pad_y}"


def render_hook_png(text: str, out_png: Path, width: int, height: int) -> None:
    """Render a crisp, centered hook banner with high-contrast typography on transparent PNG."""
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    font_path = find_bold_font()
    font_size = int(width * 0.056)
    font = ImageFont.truetype(font_path, font_size) if font_path else ImageFont.load_default()

    max_text_w = int(width * 0.88)
    words = text.split()
    lines: List[str] = []
    cur = ""
    for w in words:
        test = f"{cur} {w}".strip()
        bbox = draw.textbbox((0, 0), test, font=font)
        if bbox[2] - bbox[0] <= max_text_w or not cur:
            cur = test
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    lines = lines[:3]

    line_heights = []
    for ln in lines:
        bb = draw.textbbox((0, 0), ln, font=font)
        line_heights.append(bb[3] - bb[1])

    line_gap = int(font_size * 0.28)
    total_h = sum(line_heights) + line_gap * max(0, len(lines) - 1)
    y = max(20, (height - total_h) // 2)

    for ln, lh in zip(lines, line_heights):
        bb = draw.textbbox((0, 0), ln, font=font)
        lw = bb[2] - bb[0]
        x = (width - lw) // 2
        draw.text((x + 3, y + 3), ln, font=font, fill=(0, 0, 0, 220))
        draw.text((x, y), ln, font=font, fill=(255, 255, 255, 255))
        y += lh + line_gap

    img.save(str(out_png), "PNG")


def format_ass_time(sec: float) -> str:
    """Convert seconds to ASS timestamp H:MM:SS.cs."""
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    cs = int(round((sec - int(sec)) * 100))
    if cs >= 100:
        cs = 99
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def generate_dynamic_ass(
    segments: List[Dict],
    clip_start: float,
    clip_end: float,
    out_ass: Path,
    play_w: int,
    play_h: int,
    position: str = "lower",
) -> bool:
    """Generate word-by-word dynamic highlighted ASS subtitles."""
    clip_words: List[Dict] = []
    for seg in segments:
        for w in seg.get("words", []):
            if w["end"] >= clip_start and w["start"] <= clip_end:
                clip_words.append({
                    "start": max(0.0, w["start"] - clip_start),
                    "end": min(clip_end - clip_start, w["end"] - clip_start),
                    "word": w["word"].upper(),
                })

    if not clip_words:
        return False

    font_size = int(play_w * 0.070)
    if position == "middle":
        # Alignment=5 (middle-center) placed right at the 40%/60% gaming divider
        alignment = 5
        margin_v = 0
    else:
        alignment = 2
        margin_v = int(play_h * 0.145)

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {play_w}
PlayResY: {play_h}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Dynamic,DejaVu Sans,{font_size},&H00FFFFFF,&H0000FFFF,&H00000000,&H90000000,-1,0,0,0,100,100,0,0,1,6,3,{alignment},40,40,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events: List[str] = []
    chunk_size = 3
    for i in range(0, len(clip_words), chunk_size):
        chunk = clip_words[i : i + chunk_size]
        for active_idx, active_w in enumerate(chunk):
            t_start = format_ass_time(active_w["start"])
            next_start = (
                chunk[active_idx + 1]["start"]
                if active_idx + 1 < len(chunk)
                else active_w["end"]
            )
            t_end = format_ass_time(max(active_w["end"], next_start))

            parts = []
            for j, w in enumerate(chunk):
                clean = w["word"].replace("{", "").replace("}", "")
                if j == active_idx:
                    parts.append(r"{\c&H0000FFFF&\fscx112\fscy112}" + clean + r"{\r}")
                else:
                    parts.append(clean)
            line_text = " ".join(parts)
            events.append(f"Dialogue: 0,{t_start},{t_end},Dynamic,,0,0,0,,{line_text}")

    with open(out_ass, "w", encoding="utf-8") as f:
        f.write(header + "\n".join(events) + "\n")
    return True


def render_clip(
    source_video: Path,
    start_s: float,
    duration_s: float,
    hook_text: str,
    segments: List[Dict],
    output_mp4: Path,
    work_dir: Path,
    clip_idx: int,
    captions_enabled: bool,
    resolution: str = "1080p",
    mode: str = "irl",
    facecam_pos: str = "auto",
    fps: int = 60,
) -> None:
    """Render high-bitrate 9:16 clip (>=1080p, up to 60fps)."""
    if resolution == "1440p":
        out_w, out_h = 1440, 2560
    elif resolution == "4k":
        out_w, out_h = 2160, 3840
    else:
        out_w, out_h = 1080, 1920

    ass_path = work_dir / f"captions_{clip_idx}.ass"
    has_ass = False
    if captions_enabled:
        cap_pos = "middle" if mode == "gaming" else "lower"
        has_ass = generate_dynamic_ass(
            segments, start_s, start_s + duration_s, ass_path, out_w, out_h, position=cap_pos
        )

    if mode == "gaming":
        cam_h = int(out_h * 0.40)
        game_h = out_h - cam_h
        if facecam_pos == "auto":
            corner, center_norm = detect_facecam_region(source_video, start_s, duration_s)
        else:
            corner, center_norm = facecam_pos, None
        crop_expr = get_facecam_crop_expr(corner, center_norm)

        filter_parts = [
            "[0:v]split=2[vcam][vgame]",
            f"[vcam]{crop_expr},scale={out_w}:{cam_h}:flags=lanczos,unsharp=5:5:0.8:3:3:0.4,setsar=1[cam_scaled]",
            f"[vgame]scale=w={out_w}:h={game_h}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={out_w}:{game_h},unsharp=5:5:0.5:3:3:0.2,setsar=1[game_scaled]",
            f"[cam_scaled][game_scaled]vstack=inputs=2,drawbox=x=0:y={cam_h - 2}:w={out_w}:h=4:color=black@0.85:t=fill[stacked]",
        ]
        last_v = "[stacked]"
        if has_ass:
            esc_ass = str(ass_path).replace("\\", "/").replace(":", "\\:")
            filter_parts.append(f"[stacked]ass='{esc_ass}'[outv]")
            last_v = "[outv]"

        cmd = [
            "ffmpeg", "-y",
            "-fflags", "+genpts+discardcorrupt",
            "-err_detect", "ignore_err",
            "-ss", f"{start_s:.3f}",
            "-t", f"{duration_s:.3f}",
            "-i", str(source_video),
            "-filter_complex", ";".join(filter_parts),
            "-map", last_v,
            "-map", "0:a?",
            "-r", str(fps),
            "-af", "loudnorm=I=-14:TP=-1.0:LRA=11",
            "-c:v", "libx264",
            "-profile:v", "high",
            "-level", "4.2",
            "-preset", "fast",
            "-crf", "16",
            "-maxrate", "18M",
            "-bufsize", "36M",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "256k",
            "-ar", "48000",
            "-movflags", "+faststart",
            str(output_mp4),
            "-loglevel", "error",
        ]
        run_cmd(cmd)
        return

    vid_w = out_w
    vid_h = int(out_w * 5 / 4)
    top_hook_h = int(out_h * 0.19)
    vid_y = top_hook_h + 10

    hook_png = work_dir / f"hook_{clip_idx}.png"
    render_hook_png(hook_text, hook_png, out_w, top_hook_h)

    filter_parts = [
        f"[0:v]scale=w={vid_w}:h={vid_h}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={vid_w}:{vid_h},unsharp=5:5:0.5:3:3:0.2,setsar=1[main45]",
        f"color=c=black:s={out_w}x{out_h}:r={fps}[bg]",
        f"[bg][main45]overlay=0:{vid_y}:shortest=1[with_vid]",
        f"[with_vid][1:v]overlay=0:15[with_hook]",
    ]

    if has_ass:
        esc_ass = str(ass_path).replace("\\", "/").replace(":", "\\:")
        filter_parts.append(f"[with_hook]ass='{esc_ass}'[outv]")
        last_v = "[outv]"
    else:
        last_v = "[with_hook]"

    cmd = [
        "ffmpeg", "-y",
        "-fflags", "+genpts+discardcorrupt",
        "-err_detect", "ignore_err",
        "-ss", f"{start_s:.3f}",
        "-t", f"{duration_s:.3f}",
        "-i", str(source_video),
        "-i", str(hook_png),
        "-filter_complex", ";".join(filter_parts),
        "-map", last_v,
        "-map", "0:a?",
        "-r", str(fps),
        "-af", "loudnorm=I=-14:TP=-1.0:LRA=11",
        "-c:v", "libx264",
        "-profile:v", "high",
        "-level", "4.2",
        "-preset", "fast",
        "-crf", "16",
        "-maxrate", "18M",
        "-bufsize", "36M",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "256k",
        "-ar", "48000",
        "-movflags", "+faststart",
        str(output_mp4),
        "-loglevel", "error",
    ]
    run_cmd(cmd)


def process_video_chunk(
    video_path: Path,
    stream_title: str,
    chat_msgs: List[Tuple[float, str]],
    work_dir: Path,
    out_dir: Path,
    num_clips: int,
    clip_length: int,
    captions_enabled: bool,
    resolution: str,
    hook_text_override: str,
    whisper_model: str,
    mode: str = "irl",
    facecam_pos: str = "auto",
    gh_release_tag: str = "",
    prefix: str = "",
) -> int:
    """Analyze a downloaded VOD or recorded live chunk, render top clips, and upload incrementally."""
    wav_path = work_dir / f"{prefix}audio_16k.wav"
    total_dur = extract_audio_wav(video_path, wav_path)
    total_secs = max(1, int(math.ceil(total_dur)))
    src_fps = get_video_fps(video_path)

    audio_z = compute_audio_energy_per_sec(wav_path, total_secs)
    chat_z = compute_chat_score_per_sec(chat_msgs, total_secs)

    # Pre-select 2x candidate windows using fast audio+chat signals for smart CPU transcription
    pre_candidates = select_highlights(
        audio_z=audio_z,
        speech_z=None,
        chat_z=chat_z,
        num_clips=max(num_clips * 2, num_clips + 2),
        clip_length=clip_length,
        segments=[],
        mode=mode,
    )

    segments = transcribe_audio_smart(
        wav_path=wav_path,
        total_secs=total_secs,
        candidates=pre_candidates,
        work_dir=work_dir,
        model_size=whisper_model,
    )
    speech_z = compute_speech_score_per_sec(segments, total_secs)

    highlights = select_highlights(
        audio_z=audio_z,
        speech_z=speech_z,
        chat_z=chat_z,
        num_clips=num_clips,
        clip_length=clip_length,
        segments=segments,
        mode=mode,
    )

    for idx, (start_s, end_s, _score) in enumerate(highlights, start=1):
        dur = max(5.0, end_s - start_s)
        hook = hook_text_override.strip() or build_hook_text(segments, start_s, end_s, stream_title)
        out_file = out_dir / f"{prefix}{mode}_clip_{idx:02d}_{int(start_s)}s.mp4"
        print(f"      -> Rendering {out_file.name} ({start_s:.1f}s - {end_s:.1f}s, {src_fps}fps) | Mode: {mode}")
        render_clip(
            source_video=video_path,
            start_s=start_s,
            duration_s=dur,
            hook_text=hook,
            segments=segments,
            output_mp4=out_file,
            work_dir=work_dir,
            clip_idx=idx,
            captions_enabled=captions_enabled,
            resolution=resolution,
            mode=mode,
            facecam_pos=facecam_pos,
            fps=src_fps,
        )
        if gh_release_tag:
            upload_clip_to_gh_release(out_file, gh_release_tag)

    wav_path.unlink(missing_ok=True)
    return len(highlights)


# ---------------------------------------------------------------------------
# Live Stream Mode: Record Chunk N+1 While Processing Chunk N in Parallel
# ---------------------------------------------------------------------------

def resolve_live_stream_url(
    url: str,
    max_height: int,
    cookies_file: Optional[str],
    cookies_from_browser: Optional[str],
) -> Tuple[Optional[str], str]:
    """Resolve direct live stream manifest URL and title via yt-dlp."""
    fmt = f"bestvideo[height<={max_height}]+bestaudio/best[height<={max_height}]/best"
    has_cookies = bool((cookies_file and os.path.exists(cookies_file)) or cookies_from_browser)
    strategies = (
        [(None, True), ("web,mweb", True), ("tv_embedded,android_vr", False), ("ios", False)]
        if has_cookies
        else [(None, False), ("tv_embedded,android_vr", False), ("ios,web", False)]
    )
    for client, use_ck in strategies:
        auth_args = build_ytdlp_auth_args(
            cookies_file, cookies_from_browser, player_client=client, use_cookies=use_ck
        )
        cmd = [
            "yt-dlp",
            "--no-playlist",
            "-f", fmt,
            *auth_args,
            "--print", "title",
            "-g",
            url,
        ]
        res = run_cmd(cmd, check=False, capture=True)
        if res.returncode == 0 and res.stdout.strip():
            lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
            title = lines[0] if lines else "Live Stream"
            stream_urls = [ln for ln in lines[1:] if ln.startswith("http")]
            if stream_urls:
                return stream_urls[0], title
    return None, "Live Stream"


def record_live_chunk(
    url: str,
    chunk_ts: Path,
    duration_sec: int,
    max_height: int,
    cookies_file: Optional[str],
    cookies_from_browser: Optional[str],
) -> Tuple[bool, str]:
    """Record a live stream chunk into MPEG-TS (.ts)."""
    is_twitch = "twitch.tv" in url.lower()
    if is_twitch and shutil.which("streamlink"):
        quality = f"{max_height}p60,{max_height}p,best"
        sl_cmd = [
            "streamlink",
            "--twitch-disable-ads",
            "--hls-live-restart",
            "--retry-streams", "5",
            "--output", str(chunk_ts),
            "--force",
            url,
            quality,
        ]
        try:
            proc = subprocess.Popen(sl_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(duration_sec)
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            if chunk_ts.exists() and chunk_ts.stat().st_size > 100_000:
                return True, "Twitch Live Stream"
        except Exception:
            pass

    stream_url, title = resolve_live_stream_url(url, max_height, cookies_file, cookies_from_browser)
    if not stream_url:
        return False, title

    cmd = [
        "ffmpeg", "-y",
        "-user_agent", DEFAULT_USER_AGENT,
        "-fflags", "+genpts+discardcorrupt",
        "-err_detect", "ignore_err",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-i", stream_url,
        "-t", str(duration_sec),
        "-c", "copy",
        "-f", "mpegts",
        str(chunk_ts),
        "-loglevel", "error",
    ]
    subprocess.run(cmd, check=False)
    if chunk_ts.exists() and chunk_ts.stat().st_size > 100_000:
        return True, title
    return False, title


def run_live_pipeline(args: argparse.Namespace, out_dir: Path, max_h: int) -> None:
    """Record live stream chunks while processing the previous chunk in parallel."""
    chunk_sec = max(30, int(args.chunk_minutes * 60))
    task_queue: "queue.Queue[Optional[Tuple[int, Path, str]]]" = queue.Queue()
    total_clips_rendered = 0
    lock = threading.Lock()

    def worker() -> None:
        nonlocal total_clips_rendered
        while True:
            item = task_queue.get()
            if item is None:
                task_queue.task_done()
                break
            chunk_idx, chunk_path, title = item
            print(f"\n[Worker] Processing Live Chunk #{chunk_idx} ({chunk_path.name}) in parallel...")
            try:
                with tempfile.TemporaryDirectory(prefix=f"live_proc_{chunk_idx}_") as ptmp:
                    count = process_video_chunk(
                        video_path=chunk_path,
                        stream_title=title,
                        chat_msgs=[],
                        work_dir=Path(ptmp),
                        out_dir=out_dir,
                        num_clips=args.num_clips,
                        clip_length=args.clip_length,
                        captions_enabled=args.captions,
                        resolution=args.resolution,
                        hook_text_override=args.hook_text,
                        whisper_model=args.whisper_model,
                        mode=args.mode,
                        facecam_pos=args.facecam_pos,
                        gh_release_tag=args.gh_release_tag,
                        prefix=f"live_c{chunk_idx:03d}_",
                    )
                    with lock:
                        total_clips_rendered += count
            except Exception as exc:
                print(f"[Worker Error] Chunk #{chunk_idx} failed: {exc}")
            finally:
                chunk_path.unlink(missing_ok=True)
                task_queue.task_done()

    worker_thread = threading.Thread(target=worker, daemon=True)
    worker_thread.start()

    with tempfile.TemporaryDirectory(prefix="live_rec_") as rtmp:
        rec_dir = Path(rtmp)
        chunk_idx = 1
        print(f"[Live Mode | {args.mode.upper()}] Recording {args.chunk_minutes}-min chunks with parallel processing...")
        while True:
            if args.max_live_chunks > 0 and chunk_idx > args.max_live_chunks:
                print("[Live Mode] Reached --max-live-chunks limit. Stopping recorder.")
                break

            chunk_file = rec_dir / f"live_chunk_{chunk_idx:03d}.ts"
            print(f"\n[Recorder] Capturing Live Chunk #{chunk_idx} ({chunk_sec}s)...")
            ok, title = record_live_chunk(
                url=args.url,
                chunk_ts=chunk_file,
                duration_sec=chunk_sec,
                max_height=max_h,
                cookies_file=args.cookies or None,
                cookies_from_browser=args.cookies_from_browser or None,
            )
            if not ok:
                print("[Live Mode] Stream ended or became unavailable. Waiting for final chunk to finish...")
                break

            print(f"[Recorder] Chunk #{chunk_idx} captured -> queued for parallel editing while Chunk #{chunk_idx + 1} records.")
            task_queue.put((chunk_idx, chunk_file, title))
            chunk_idx += 1

        task_queue.put(None)
        task_queue.join()
        worker_thread.join()

    print(f"\nLive session complete! Total clips saved: {total_clips_rendered} in {out_dir.resolve()}")


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Automated 9:16 stream clipper with Gaming (40% facecam / 60% gameplay), IRL, and Podcast modes."
    )
    parser.add_argument("url", help="YouTube, Twitch, or Kick stream/VOD URL")
    parser.add_argument(
        "--mode",
        choices=["gaming", "irl", "podcast"],
        default="irl",
        help="Stream niche layout & scoring mode (gaming, irl, podcast)",
    )
    parser.add_argument(
        "--facecam-pos",
        choices=["auto", "bottom-left", "bottom-right", "top-left", "top-right"],
        default="auto",
        help="Facecam corner for gaming split-screen (default: auto-detect via multi-frame OpenCV)",
    )
    parser.add_argument("--num-clips", type=int, default=3, help="Number of clips per VOD or per live chunk (default: 3)")
    parser.add_argument("--clip-length", type=int, default=45, help="Length of each clip in seconds (default: 45)")
    parser.add_argument(
        "--captions",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable/disable dynamic captions (use --captions or --no-captions)",
    )
    parser.add_argument(
        "--resolution",
        choices=["1080p", "1440p", "4k"],
        default="1080p",
        help="Output 9:16 resolution (default: 1080p = 1080x1920)",
    )
    parser.add_argument("--hook-text", default="", help="Optional custom hook text override (IRL/Podcast)")
    parser.add_argument("--whisper-model", default="auto", help="Whisper model size (auto, tiny, base, small, medium)")
    parser.add_argument("--output-dir", default="output_clips", help="Directory to save finished clips")

    parser.add_argument("--start-time", default="", help="Optional VOD start time (HH:MM:SS, MM:SS, or seconds)")
    parser.add_argument("--end-time", default="", help="Optional VOD end time (HH:MM:SS, MM:SS, or seconds)")

    parser.add_argument("--live", action="store_true", help="Enable live stream chunked recording + parallel processing")
    parser.add_argument("--chunk-minutes", type=float, default=15.0, help="Live chunk duration in minutes (default: 15)")
    parser.add_argument("--max-live-chunks", type=int, default=0, help="Max live chunks to record (0 = until stream ends)")

    parser.add_argument("--cookies", default="", help="Path to Netscape cookies.txt file to bypass YouTube bot checks")
    parser.add_argument("--cookies-from-browser", default="", help="Browser name for local cookies (e.g. chrome, firefox)")
    parser.add_argument("--gh-release-tag", default="", help="Optional GitHub Release tag to upload each clip immediately")

    args = parser.parse_args()
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    max_h = 1080 if args.resolution == "1080p" else 1440

    if args.live:
        run_live_pipeline(args, out_dir, max_h)
        return

    with tempfile.TemporaryDirectory(prefix="stream_clipper_") as tmp:
        work_dir = Path(tmp)
        video_path, stream_title, offset_sec = download_stream(
            url=args.url,
            work_dir=work_dir,
            max_height=max_h,
            start_time=args.start_time or None,
            end_time=args.end_time or None,
            cookies_file=args.cookies or None,
            cookies_from_browser=args.cookies_from_browser or None,
        )
        max_chat_dur = None
        if args.start_time or args.end_time:
            end_s = parse_timestamp_to_seconds(args.end_time) if args.end_time else None
            if end_s is not None:
                max_chat_dur = max(0.0, end_s - offset_sec)

        chat_msgs = download_chat_timestamps(args.url, work_dir, offset_sec=offset_sec, max_duration_sec=max_chat_dur)
        print(f"[3/5] Analyzing audio, speech, and highlights (mode={args.mode})...")
        count = process_video_chunk(
            video_path=video_path,
            stream_title=stream_title,
            chat_msgs=chat_msgs,
            work_dir=work_dir,
            out_dir=out_dir,
            num_clips=args.num_clips,
            clip_length=args.clip_length,
            captions_enabled=args.captions,
            resolution=args.resolution,
            hook_text_override=args.hook_text,
            whisper_model=args.whisper_model,
            mode=args.mode,
            facecam_pos=args.facecam_pos,
            gh_release_tag=args.gh_release_tag,
        )

    print(f"\nDone! Saved {count} clips to: {out_dir.resolve()}")


if __name__ == "__main__":
    main()
