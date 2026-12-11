# Stream Clipper Pro

Automated highlight detection and **9:16 vertical editing** pipeline for **YouTube, Twitch, and Kick** streams (Gaming, IRL, Podcasts).

## Features
- **Live Stream Parallel Mode (`--live`)**: Records the live stream in chunks of `--chunk-minutes` (e.g. 15 min), immediately processes each finished chunk on a background worker while recording the next chunk in parallel, and continues until the stream ends.
- **Specific VOD Section (`--start-time` / `--end-time`)**: For long finished streams, download and process only the exact timestamp range you want (e.g. `00:30:00` to `01:45:00`) instead of downloading the whole 6-hour VOD.
- **YouTube Anti-Bot Mitigation**: Automatic `yt-dlp` client fallbacks (`tv_embedded`, `android_vr`, `ios`), request pacing, plus `--cookies cookies.txt` (or GitHub Secret `YT_COOKIES`) when YouTube blocks cloud IPs.
- **Multi-Signal Highlight Detection**: Combines audio loudness/energy spikes, chat excitement velocity + emote density, and speech emotion/pace via `faster-whisper`.
- **9:16 Vertical Canvas (1080p / 1440p / 4K)**:
  - Centered **4:5 video frame** (`1080x1350` at 1080p) with pure black top and bottom bars.
  - **Upper-portion Hook**: Auto-extracted punchy headline (or custom `--hook-text`).
  - **Dynamic Captions (On/Off)**: Word-by-word highlighted ASS subtitles (`--captions` / `--no-captions`).

---

## Avoiding YouTube Bot Blocks on Cloud Runners
YouTube sometimes blocks datacenter IPs (GitHub Actions / Google Colab) with *"Sign in to confirm you're not a bot"*. The tool automatically tries `tv_embedded` / `android_vr` / `ios` clients first. If YouTube still asks to sign in:
1. Export your YouTube cookies from Chrome/Firefox using a **Get cookies.txt LOCALLY** extension.
2. **On GitHub Actions**: Go to your repo **Settings → Secrets and variables → Actions → New repository secret**, name it `YT_COOKIES`, and paste the contents of `cookies.txt`. The workflow will load it automatically.
3. **On Google Colab**: Check `UPLOAD_COOKIES_TXT` in the notebook form and select your `cookies.txt`.

---

## CLI Examples

**1. Live Stream (15-min chunks, parallel processing):**
```bash
python clipper.py "https://www.youtube.com/watch?v=LIVE_ID" \
  --live --chunk-minutes 15 --num-clips 3 --clip-length 45 --captions
```

**2. Specific Section of a Long Finished VOD:**
```bash
python clipper.py "https://www.youtube.com/watch?v=VOD_ID" \
  --start-time 01:10:00 --end-time 02:30:00 --num-clips 5 --clip-length 45
```

**3. With Cookies File:**
```bash
python clipper.py "https://www.youtube.com/watch?v=VOD_ID" --cookies cookies.txt
```
