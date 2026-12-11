# Stream Clipper Pro

Automated highlight detection and **9:16 vertical editing** pipeline for **YouTube, Twitch, and Kick** streams.

## Stream Modes (`--mode`)
- **`gaming`**: Full `9:16` (`1080x1920`+) split-screen — **Top 40%** gamer facecam (auto-detected via OpenCV or manually chosen via `--facecam-pos`), **Bottom 60%** gameplay, and **dynamic captions in the middle** along the split line.
- **`irl`**: `9:16` black canvas with centered **4:5 video**, **upper-portion Hook**, and dynamic captions.
- **`podcast`**: `9:16` black canvas with centered **4:5 video**, **upper-portion Hook**, and speech/banter-weighted highlight detection.

## Live & VOD Capabilities
- **Live Stream Parallel Mode (`--live`)**: Records each `--chunk-minutes` segment while the background worker processes and renders clips from the previous chunk in parallel. Clips are generated **per chunk** as the stream runs.
- **Specific VOD Section (`--start-time` / `--end-time`)**: Download and clip only a specific timestamp range from long finished streams.
- **YouTube Anti-Bot Mitigation**: Multi-client fallback (`tv_embedded`, `android_vr`, `ios`) + `--cookies cookies.txt` (or GitHub Secret `YT_COOKIES`).
