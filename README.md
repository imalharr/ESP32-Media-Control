# ESP32 Media Control

A Python host companion bridge that streams real-time Spotify playback telemetry, word-level synchronized lyrics (via WhisperX forced alignment), and rendered Indic-script `128x32` OLED bitmaps over HTTP to an ESP32 display device.

> **Repository Scope Note:** This repository contains **only the Python host companion bridge**. The ESP32 `.ino` microcontroller firmware is **not included in this repository**; any ESP32 sketch implementing the HTTP endpoints documented under [ESP32 HTTP API Contract](#esp32-http-api-contract) can serve as the display receiver.

## Key Features

- **50 Hz Local Clock Interpolation:** Polls Spotify Web API playback state every `0.50 s` and interpolates playback progress locally at `50 Hz` (`0.02 s` loop) using `time.monotonic()` plus a configurable `LYRIC_OFFSET` lead time.
- **Non-Blocking Bounded ESP32 HTTP Queue:** Dispatches all device requests through a single persistent `requests.Session` on a dedicated worker thread backed by `queue.Queue(maxsize=16)`, evicting the oldest stale frame when full to prevent ESP32 socket exhaustion or `ReadTimeout` stalls.
- **Dual-Mode Lyrics (`LINE` -> `WORD`):** Begins streaming line-level lyrics immediately on track change while downloading audio and running forced alignment asynchronously in a background thread, switching seamlessly to word-level sync once ready.
- **4-Tier Lyrics Fallback Cascade:** Resolves line-level lyrics in priority order:
  1. **Spotify internal `color-lyrics`** (requires optional `SPOTIFY_SP_DC` cookie; exact `track_id` match)
  2. **LRCLIB** (`lrclib.net`, no credentials required)
  3. **Musixmatch** (via `syncedlyrics`, no credentials required)
  4. **Genius** (via `lyricsgenius`, requires optional `GENIUS_ACCESS_TOKEN`; evenly distributes lines across track duration)
- **WhisperX Forced Alignment & Caching:** Downloads track audio via `yt-dlp` (`audio_cache/<song-key>.wav`) and aligns lyrics using `whisperx` (`wav2vec2` forced alignment on CPU, no ASR/VAD) with padded line windows (`-0.3 s` / `+0.6 s`) and `[0.04 s, 1.2 s]` outlier duration smoothing, caching word timings in `lyric_cache/<song-key>.json`.
- **Native Devanagari & Bengali OLED Bitmaps:** Detects Unicode script ranges (`U+0900..U+097F` Devanagari, `U+0980..U+09FF` Bengali) and renders centered `128x32` 1-bit monochrome bitmaps with Pillow and bundled Noto Sans fonts, packed row-major MSB-first into a `1024`-character hex payload.

## Architecture & Data Flow

```text
+-------------------+      0.5s Poll       +----------------------------------+
|  Spotify Web API  | -------------------> |        spotify_to_esp32.py       |
+-------------------+                      | - 50 Hz monotonic playback clock |
                                           | - Bounded HTTP queue (maxsize=16)|
+-------------------+   4-Tier Lyrics +    | - 128x32 1-bit OLED bitmap pack  |
|   word_lyrics.py  | <------------------> +----------------------------------+
| - Spotify / LRCLIB|                         |             |              |
| - Musixmatch/Genius                         | GET /song   | GET /lyric   | POST /bitmap
| - yt-dlp + ffmpeg |                         v             v              v
| - WhisperX align  |                      +----------------------------------+
+-------------------+                      |        ESP32 Display Receiver    |
                                           |      (http://<ESP32_IP>:80)      |
                                           +----------------------------------+
```

## ESP32 HTTP API Contract

The host sends requests to `http://<ESP32_IP>` over your local network:

| Endpoint | Method | Trigger / Cadence | Payload |
|---|---|---|---|
| `/song` | `GET` | On track change and every `> 1.5 s` | Query params: `title`, `artist`, `duration` (ms), `progress` (ms), `playing` (`1` or `0`) |
| `/lyric` | `GET` | On active lyric change when script is Latin (or Pillow unavailable) | Query param: `text` (active word or sentence-cased lyric line) |
| `/bitmap` | `POST` | On active lyric change when script is Devanagari or Bengali | Header `Content-Type: text/plain`; body is a `1024`-char lowercase hex string (`512` bytes, `128x32` 1-bit row-major MSB-first) |

## Project Structure

```text
ESP32-Media-Control/
├── spotify_to_esp32.py                 # Main Spotify polling loop, clock, HTTP queue, OLED bitmap packer
├── word_lyrics.py                      # 4-tier lyrics resolver, yt-dlp downloader, WhisperX word aligner
├── fonts/
│   ├── NotoSansBengali-Regular.ttf     # Bundled Bengali TrueType font for 128x32 OLED bitmaps
│   └── NotoSansDevanagari-Regular.ttf  # Bundled Devanagari TrueType font for 128x32 OLED bitmaps
├── requirements.txt                    # Python dependencies
├── .env.example                        # Environment variable template
├── .gitignore                          # Excludes .env, .cache, lyric_cache/, audio_cache/, venvs
└── README.md
```

Runtime-generated (gitignored) artifacts created inside the repository directory:
- `.cache` — Spotipy OAuth token cache
- `lyric_cache/` — Per-song JSON word-alignment cache
- `audio_cache/` — Per-song WAV files downloaded by `yt-dlp`

## Prerequisites & Setup

### System Prerequisites
- **Python 3.10 – 3.12** (recommended for WhisperX / PyTorch compatibility)
- **`ffmpeg`** installed and available on your system `PATH` (required by `yt-dlp` for WAV audio extraction and by `whisperx` for audio loading)
- A **Spotify Developer App** from the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) with redirect URI set to `http://127.0.0.1:8888/callback`

### Installation

1. Clone the repository and create a virtual environment:
   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .venv\Scripts\Activate.ps1
   # Linux / macOS:
   source .venv/bin/activate
   ```
2. Install Python dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Configure environment variables:
   ```bash
   cp .env.example .env
   ```
   Edit `.env` and fill in your credentials and device IP:

   | Variable | Required | Default | Description |
   |---|---|---|---|
   | `SPOTIFY_CLIENT_ID` | Yes | — | Spotify Developer App Client ID (also accepts `SPOTIPY_CLIENT_ID`) |
   | `SPOTIFY_CLIENT_SECRET` | Yes | — | Spotify Developer App Client Secret (also accepts `SPOTIPY_CLIENT_SECRET`) |
   | `SPOTIFY_REDIRECT_URI` | No | `http://127.0.0.1:8888/callback` | OAuth callback URI matching your Spotify app |
   | `ESP32_IP` | No | `192.168.1.100` | Local IP address of your ESP32 display |
   | `LYRIC_OFFSET` | No | `0.3` | Timing lead in seconds added to playback position |
   | `SPOTIFY_SP_DC` | No | `""` | Spotify Web Player `sp_dc` cookie for official line-synced lyrics |
   | `GENIUS_ACCESS_TOKEN` | No | `""` | Genius API token for last-resort duration-estimated lyrics |
   | `FONT_LATIN` | No | `""` | Optional path to a custom TrueType font for Latin bitmap rendering |

## Usage

Start the companion bridge:

```bash
python spotify_to_esp32.py
```

- **First run:** Spotipy opens a browser window for Spotify OAuth authorization and saves the refresh token to `.cache`.
- **First song alignment:** WhisperX downloads its `wav2vec2` alignment model once on first use, while `LINE` mode displays synced lyrics immediately until `WORD` mode becomes ready.
- **Timing tuning:** Adjust `LYRIC_OFFSET` in `.env` (or export it in your shell) if lyrics lead or lag slightly behind your audio output.
