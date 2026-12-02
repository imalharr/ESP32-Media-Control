import os
import sys
import time
import queue
import threading
import requests
import spotipy
from spotipy.oauth2 import SpotifyOAuth

from word_lyrics import (
    get_word_timings,
    get_current_word,
    get_lines_with_fallback,
    to_sentence_case,
    detect_script,
)

# ============================================================
# CONFIG
# ============================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_env_file(env_path):
    """Load optional .env file without overriding existing environment variables."""
    if not os.path.isfile(env_path):
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(env_path, override=False)
        return
    except ImportError:
        pass

    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[len("export "):].strip()
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                    value = value[1:-1]
                if key:
                    os.environ.setdefault(key, value)
    except OSError:
        pass


_load_env_file(os.path.join(BASE_DIR, ".env"))

CLIENT_ID = (os.environ.get("SPOTIFY_CLIENT_ID") or os.environ.get("SPOTIPY_CLIENT_ID") or "").strip()
CLIENT_SECRET = (os.environ.get("SPOTIFY_CLIENT_SECRET") or os.environ.get("SPOTIPY_CLIENT_SECRET") or "").strip()
REDIRECT_URI = (
    os.environ.get("SPOTIFY_REDIRECT_URI")
    or os.environ.get("SPOTIPY_REDIRECT_URI")
    or "http://127.0.0.1:8888/callback"
).strip()
SPOTIFY_SCOPE = "user-read-currently-playing user-read-playback-state"

_raw_esp32_ip = (os.environ.get("ESP32_IP") or "").strip()
ESP32_IP_UNSET = not _raw_esp32_ip
ESP32_IP = _raw_esp32_ip or "192.168.1.100"

_raw_offset = (os.environ.get("LYRIC_OFFSET") or "0.3").strip()
try:
    LYRIC_OFFSET = float(_raw_offset)
    LYRIC_OFFSET_INVALID = False
except ValueError:
    LYRIC_OFFSET = 0.3
    LYRIC_OFFSET_INVALID = True

GENIUS_ACCESS_TOKEN = (os.environ.get("GENIUS_ACCESS_TOKEN") or "").strip()
SPOTIFY_SP_DC = (os.environ.get("SPOTIFY_SP_DC") or "").strip()

FONTS_DIR = os.path.join(BASE_DIR, "fonts")
FONT_DEVANAGARI = os.path.join(FONTS_DIR, "NotoSansDevanagari-Regular.ttf")
FONT_BENGALI = os.path.join(FONTS_DIR, "NotoSansBengali-Regular.ttf")
FONT_LATIN = (os.environ.get("FONT_LATIN") or "").strip() or os.path.join(FONTS_DIR, "DejaVuSans.ttf")

OLED_W, OLED_H = 128, 32

try:
    # pyrefly: ignore [missing-import]
    from PIL import Image, ImageDraw, ImageFont
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False
    print("[bitmap] Pillow not installed. Indic scripts will fall back to text.")

SPOTIFY_POLL_INTERVAL = 0.50
DISPLAY_LOOP_INTERVAL = 0.02


def validate_config():
    """Validate required credentials and emit warnings for optional configuration."""
    missing = [
        name
        for name, val in [
            ("SPOTIFY_CLIENT_ID", CLIENT_ID),
            ("SPOTIFY_CLIENT_SECRET", CLIENT_SECRET),
        ]
        if not val
    ]
    if missing:
        print(
            f"[CONFIG ERROR] Missing required environment variable(s): {', '.join(missing)}. "
            "Copy .env.example to .env and fill in your Spotify Developer credentials, or export them before running.",
            file=sys.stderr,
        )
        sys.exit(1)

    if ESP32_IP_UNSET:
        print("[config] Warning: ESP32_IP not set; defaulting to 192.168.1.100.")
    if LYRIC_OFFSET_INVALID:
        print(f"[config] Warning: Invalid LYRIC_OFFSET={_raw_offset!r}; defaulting to 0.3.")
    if not SPOTIFY_SP_DC:
        print("[config] Warning: SPOTIFY_SP_DC not set — skipping Spotify color-lyrics tier; LRCLIB/Musixmatch remain active.")
    if not GENIUS_ACCESS_TOKEN:
        print("[config] Warning: GENIUS_ACCESS_TOKEN not set — Genius fallback tier disabled; LRCLIB/Musixmatch remain active.")


def create_spotify_client():
    return spotipy.Spotify(
        auth_manager=SpotifyOAuth(
            client_id=CLIENT_ID,
            client_secret=CLIENT_SECRET,
            redirect_uri=REDIRECT_URI,
            scope=SPOTIFY_SCOPE,
            cache_path=os.path.join(BASE_DIR, ".cache"),
        )
    )

# ============================================================
# SINGLE-THREADED WORKER QUEUE (Kills ReadTimeout completely)
# ============================================================
# Reusing one persistent HTTP session prevents opening dozens of dangling sockets
http_session = requests.Session()
adapter = requests.adapters.HTTPAdapter(pool_connections=1, pool_maxsize=2, max_retries=0)
http_session.mount("http://", adapter)

esp_queue = queue.Queue(maxsize=16)

def _esp32_worker():
    """Consumes requests sequentially so the ESP32 is never bombarded."""
    while True:
        job = esp_queue.get()
        if job is None:
            break
        method, url, kwargs = job
        try:
            if method == "GET":
                http_session.get(url, timeout=0.8, **kwargs)
            elif method == "POST":
                http_session.post(url, timeout=1.0, **kwargs)
        except requests.RequestException:
            # Silent skip on transient dropped packets so thread never crashes
            pass
        finally:
            esp_queue.task_done()

_worker_started = False


def _ensure_worker_started():
    global _worker_started
    if not _worker_started:
        threading.Thread(target=_esp32_worker, daemon=True).start()
        _worker_started = True

def enqueue_esp(method, endpoint, **kwargs):
    """Drop stale jobs if the queue backs up during ultra-fast word transitions."""
    if esp_queue.full():
        try:
            esp_queue.get_nowait()
            esp_queue.task_done()
        except queue.Empty:
            pass
    url = f"http://{ESP32_IP}{endpoint}"
    try:
        esp_queue.put_nowait((method, url, kwargs))
    except queue.Full:
        pass

# ============================================================
# BITMAP PACKING
# ============================================================
def _load_font(font_path, font_size):
    if font_path and os.path.isfile(font_path):
        try:
            return ImageFont.truetype(font_path, font_size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=font_size)
    except TypeError:
        return ImageFont.load_default()


def render_bitmap(text, font_size=18):
    if not PIL_AVAILABLE:
        return None
    script = detect_script(text)
    font_path = {
        "devanagari": FONT_DEVANAGARI,
        "bengali": FONT_BENGALI,
    }.get(script, FONT_LATIN)

    img = Image.new("1", (OLED_W, OLED_H), 0)
    draw = ImageDraw.Draw(img)

    font = _load_font(font_path, font_size)
    if font is None:
        return None

    bbox = draw.textbbox((0, 0), text, font=font)
    w, _h = bbox[2] - bbox[0], bbox[3] - bbox[1]

    # Only shrink scalable TrueType fonts; Pillow <10.1 bitmap default fonts have fixed size.
    scalable = isinstance(font, ImageFont.FreeTypeFont)
    while scalable and w > OLED_W and font_size > 8:
        font_size -= 2
        font = _load_font(font_path, font_size)
        bbox = draw.textbbox((0, 0), text, font=font)
        w, _h = bbox[2] - bbox[0], bbox[3] - bbox[1]

    draw.text((OLED_W // 2, OLED_H // 2), text, font=font, fill=1, anchor="mm")
    return pack_bitmap_to_hex(img)

def pack_bitmap_to_hex(img):
    w, h = img.size
    row_bytes = (w + 7) // 8
    buf = bytearray(row_bytes * h)
    px = img.load()
    for y in range(h):
        for x in range(w):
            if px[x, y]:
                buf[y * row_bytes + (x // 8)] |= (0x80 >> (x % 8))
    return buf.hex()

def send_lyric_async(lyric):
    if not lyric:
        return
    if detect_script(lyric) != "latin" and PIL_AVAILABLE:
        hex_data = render_bitmap(lyric)
        if hex_data:
            enqueue_esp("POST", "/bitmap", data=hex_data, headers={"Content-Type": "text/plain"})
            return

    enqueue_esp("GET", "/lyric", params={"text": lyric})

def send_song_telemetry(title, artist, duration_ms, progress_ms, is_playing):
    params = {
        "title": title,
        "artist": artist,
        "duration": duration_ms,
        "progress": int(progress_ms),
        "playing": 1 if is_playing else 0
    }
    enqueue_esp("GET", "/song", params=params)

# ============================================================
# WORD-LEVEL STATE
# ============================================================
_word_lock = threading.Lock()
_word_state = {"song_key": None, "words": None}

def _background_word_fetch(title, artist, duration_seconds, track_id, song_key):
    try:
        words = get_word_timings(title, artist, duration_seconds, GENIUS_ACCESS_TOKEN, track_id, SPOTIFY_SP_DC)
        with _word_lock:
            if _word_state["song_key"] == song_key:
                _word_state["words"] = words
                if words:
                    print("\n[WORD SYNC] Alignment finished! Switched to WORD mode.\n")
                else:
                    print("\n[WORD SYNC] Alignment failed. Kept LINE mode.\n")
    except Exception as e:
        print(f"\n[WORD SYNC] Error: {e}\n")

def start_word_fetch(title, artist, duration_seconds, track_id):
    song_key = f"{title}|{artist}"
    with _word_lock:
        _word_state["song_key"] = song_key
        _word_state["words"] = None
    threading.Thread(
        target=_background_word_fetch,
        args=(title, artist, duration_seconds, track_id, song_key),
        daemon=True
    ).start()

def get_ready_word(position_seconds):
    with _word_lock:
        words = _word_state["words"]
    if not words:
        return None
    return get_current_word(words, position_seconds)

def get_current_lyric(lyrics, position):
    if not lyrics:
        return ""
    current = ""
    for line in lyrics:
        if line["start"] <= position:
            current = line["text"]
        else:
            break
    return to_sentence_case(current)

# ============================================================
# LOCAL PLAYBACK CLOCK & MAIN LOOP
# ============================================================
clock_position = 0.0
clock_anchor = time.monotonic()
clock_is_playing = False
next_spotify_poll = 0.0

def get_local_position():
    if not clock_is_playing:
        return clock_position
    return clock_position + (time.monotonic() - clock_anchor)

def main():
    global clock_position, clock_anchor, clock_is_playing, next_spotify_poll

    validate_config()
    sp = create_spotify_client()
    _ensure_worker_started()

    last_track_id = None
    last_sent_lyric = None
    current_lyrics = []
    last_telemetry_time = 0.0

    print("\n========================================")
    print("     POCKET MEDIA REMOTE (STABLE)       ")
    print("========================================\n")

    while True:
        try:
            now = time.monotonic()

            # Authoritative poll from Spotify
            if now >= next_spotify_poll:
                next_spotify_poll = now + SPOTIFY_POLL_INTERVAL
                playback = sp.current_playback()

                if not playback or not playback.get("item"):
                    clock_is_playing = False
                    time.sleep(DISPLAY_LOOP_INTERVAL)
                    continue

                track = playback["item"]
                track_id = track["id"]
                title = track["name"]
                artist = track["artists"][0]["name"]
                duration_ms = track["duration_ms"]
                position_ms = playback.get("progress_ms", 0)
                is_playing = playback.get("is_playing", False)

                clock_position = position_ms / 1000.0
                clock_anchor = time.monotonic()
                clock_is_playing = is_playing

                # Rate-limit telemetry to once every 1.5 seconds or immediately on track change
                if (now - last_telemetry_time > 1.5) or (track_id != last_track_id):
                    send_song_telemetry(title, artist, duration_ms, position_ms, is_playing)
                    last_telemetry_time = now

                if track_id != last_track_id:
                    print(f"\n[NOW PLAYING] {title} - {artist}")
                    current_lyrics = get_lines_with_fallback(
                        title, artist,
                        duration_seconds=duration_ms / 1000,
                        genius_token=GENIUS_ACCESS_TOKEN,
                        track_id=track_id,
                        sp_dc_cookie=SPOTIFY_SP_DC
                    ) or []

                    start_word_fetch(title, artist, duration_ms / 1000, track_id)
                    last_track_id = track_id
                    last_sent_lyric = None

            position_seconds = get_local_position()
            adjusted_position = position_seconds + LYRIC_OFFSET

            word = get_ready_word(adjusted_position)
            if word:
                current_lyric = word
                mode = "WORD"
            else:
                current_lyric = get_current_lyric(current_lyrics, adjusted_position)
                mode = "LINE"

            if current_lyric != last_sent_lyric:
                min_sec = f"{int(position_seconds)//60}:{int(position_seconds)%60:02d}"
                print(f"{min_sec} | {mode} | {current_lyric}")
                send_lyric_async(current_lyric)
                last_sent_lyric = current_lyric

            time.sleep(DISPLAY_LOOP_INTERVAL)

        except KeyboardInterrupt:
            print("\nStopping...")
            break
        except Exception as e:
            print(f"Error: {e}")
            time.sleep(2)


if __name__ == "__main__":
    main()