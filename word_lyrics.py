"""
word_lyrics.py

Turns line-level lyrics into real word-level timestamps using
yt-dlp (audio) + WhisperX (wav2vec2 forced alignment only, no ASR/VAD),
and caches the result per-song.

Includes:
- Sentence-case correction (not Every-Word-Capitalized)
- Padded alignment windows + outlier smoothing (helps on fast songs)
"""

import os
import re
import json
import subprocess
import requests
from unidecode import unidecode

try:
    import whisperx
except ImportError:
    whisperx = None

# ============================================================
# CONFIG
# ============================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "lyric_cache")
AUDIO_DIR = os.path.join(BASE_DIR, "audio_cache")
DEVICE = "cpu"
LANGUAGE = "en"

# How much extra time to give the aligner on each side of a line's
# reported start/end. Fast songs benefit from more padding.
ALIGN_PAD_START = 0.3
ALIGN_PAD_END = 0.6

# Word durations outside this range are treated as alignment errors
# and smoothed using their neighbors instead.
MIN_WORD_DUR = 0.04
MAX_WORD_DUR = 1.2

_ALIGN_MODEL = None
_ALIGN_METADATA = None


def _get_align_model():
    global _ALIGN_MODEL, _ALIGN_METADATA
    if whisperx is None:
        raise ImportError("whisperx is not installed — run: pip install whisperx")
    if _ALIGN_MODEL is None:
        print("[whisperx] loading alignment model (one-time, this takes a bit)...")
        _ALIGN_MODEL, _ALIGN_METADATA = whisperx.load_align_model(
            language_code=LANGUAGE, device=DEVICE
        )
    return _ALIGN_MODEL, _ALIGN_METADATA


# ============================================================
# TEXT HELPERS
# ============================================================

_SENTENCE_END = re.compile(r'([.!?।]\s*)')  # ।  = Devanagari/Bengali danda


def to_sentence_case(text):
    """Lowercase everything except the first letter after a sentence boundary,
    instead of Title Casing Every Word."""
    if not text:
        return text

    parts = _SENTENCE_END.split(text)
    out = []
    capitalize_next = True

    for part in parts:
        if _SENTENCE_END.fullmatch(part):
            out.append(part)
            capitalize_next = True
            continue

        part = part.lower()

        if capitalize_next:
            for i, ch in enumerate(part):
                if ch.isalpha():
                    part = part[:i] + ch.upper() + part[i + 1:]
                    break

        out.append(part)
        capitalize_next = False

    return "".join(out)


_TITLE_NOISE = re.compile(
    r"""
    \s*[\(\[][^\)\]]*[\)\]]      |  # anything in (...) or [...]
    \s*-\s*(complete\s+)?original\s+recording.* |
    \s*-\s*remaster(ed)?.*        |
    \s*-\s*live.*                 |
    \s*-\s*mono.*                 |
    \s*-\s*stereo.*
    """,
    re.IGNORECASE | re.VERBOSE,
)


def clean_title(title):
    """Strips common noise (version tags, '(From "Movie")', '- Remastered',
    etc.) that lyric databases won't match against."""
    cleaned = _TITLE_NOISE.sub("", title).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned if cleaned else title


def detect_script(text):
    """Returns 'devanagari', 'bengali', or 'latin' based on the characters present."""
    for ch in text:
        cp = ord(ch)
        if 0x0900 <= cp <= 0x097F:
            return "devanagari"
        if 0x0980 <= cp <= 0x09FF:
            return "bengali"
    return "latin"


# ============================================================
# HELPERS
# ============================================================

def _song_key(title, artist):
    raw = f"{title}-{artist}".lower()
    raw = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    return raw


def _cache_path(key):
    return os.path.join(CACHE_DIR, f"{key}.json")


def _audio_path(key):
    return os.path.join(AUDIO_DIR, f"{key}.wav")


# ============================================================
# STEP 1: LRCLIB LINE LYRICS
# ============================================================

def _fetch_lrclib_once(title, artist):
    url = "https://lrclib.net/api/get"
    params = {"track_name": title, "artist_name": artist}

    try:
        resp = requests.get(url, params=params, timeout=10)
        if not resp.ok:
            return None
        data = resp.json()
    except Exception as e:
        print(f"[lyrics] LRCLIB connection error: {e}")
        return None

    return data.get("syncedLyrics")


_spotify_token_cache = {"token": None, "expires_at": 0}


def _get_spotify_web_token(sp_dc_cookie):
    """Exchanges the sp_dc browser cookie for a short-lived internal access
    token used by open.spotify.com itself (not the public Web API, and not
    your app's client credentials)."""
    import time as _time

    if _spotify_token_cache["token"] and _time.time() < _spotify_token_cache["expires_at"]:
        return _spotify_token_cache["token"]

    try:
        resp = requests.get(
            "https://open.spotify.com/get_access_token",
            params={"reason": "transport", "productType": "web-player"},
            cookies={"sp_dc": sp_dc_cookie},
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Accept": "application/json",
            },
            timeout=10,
        )
    except requests.RequestException as e:
        print(f"[lyrics] Spotify token request failed: {e}")
        return None

    if not resp.ok:
        print(f"[lyrics] Spotify token request returned HTTP {resp.status_code} "
              f"— your sp_dc cookie is probably expired or wrong. "
              f"Response preview: {resp.text[:150]!r}")
        return None

    try:
        data = resp.json()
    except ValueError:
        print(f"[lyrics] Spotify token response wasn't JSON "
              f"(likely a login/captcha page, meaning sp_dc is stale). "
              f"Response preview: {resp.text[:150]!r}")
        return None

    token = data.get("accessToken")
    if not token:
        print(f"[lyrics] Spotify token response had no accessToken: {data}")
        return None

    _spotify_token_cache["token"] = token
    _spotify_token_cache["expires_at"] = _time.time() + 3000
    return token


def fetch_spotify_lyrics_lines(track_id, sp_dc_cookie):
    """Uses Spotify's own internal lyrics endpoint (the one that powers the
    official Lyrics feature in the app). Matches by exact track_id, so no
    fuzzy title/artist search needed — most reliable source when it has data."""
    if not track_id or not sp_dc_cookie:
        return None

    token = _get_spotify_web_token(sp_dc_cookie)
    if not token:
        return None

    try:
        resp = requests.get(
            f"https://spclient.wg.spotify.com/color-lyrics/v2/track/{track_id}",
            params={"format": "json", "market": "from_token"},
            headers={
                "Authorization": f"Bearer {token}",
                "App-Platform": "WebPlayer",
                "User-Agent": "Mozilla/5.0",
            },
            timeout=10,
        )
        if not resp.ok:
            return None
        data = resp.json()
    except Exception as e:
        print(f"[lyrics] Spotify lyrics error: {e}")
        return None

    lyrics_obj = data.get("lyrics", {})
    if lyrics_obj.get("syncType") != "LINE_SYNCED":
        return None  # Spotify has it but only unsynced — skip, let other sources try

    raw_lines = lyrics_obj.get("lines", [])
    lines = []
    for i, line in enumerate(raw_lines):
        text = (line.get("words") or "").strip()
        if not text:
            continue
        start = int(line.get("startTimeMs", 0)) / 1000.0
        lines.append({"text": text, "start": start})

    for i, line in enumerate(lines):
        if i + 1 < len(lines):
            line["end"] = lines[i + 1]["start"]
        else:
            line["end"] = line["start"] + 6.0

    return lines if lines else None


def fetch_lrclib_lines(title, artist):
    synced = _fetch_lrclib_once(clean_title(title), artist)
    if not synced and clean_title(title) != title:
        synced = _fetch_lrclib_once(title, artist)

    if not synced:
        return None

    lines = []
    pattern = re.compile(r"\[(\d+):(\d+\.\d+)\](.*)")
    for raw_line in synced.splitlines():
        match = pattern.match(raw_line)
        if not match:
            continue
        minutes, seconds, text = match.groups()
        text = text.strip()
        if not text:
            continue
        start = int(minutes) * 60 + float(seconds)
        lines.append({"text": text, "start": start})

    for i, line in enumerate(lines):
        if i + 1 < len(lines):
            line["end"] = lines[i + 1]["start"]
        else:
            line["end"] = line["start"] + 6.0

    return lines


# ============================================================
# STEP 1b: BACKUP LYRICS SOURCES (Musixmatch, Genius)
# ============================================================

def fetch_musixmatch_lines(title, artist):
    """Backup source when LRCLIB has nothing. Returns the same
    [{"text":..., "start":..., "end":...}] shape as fetch_lrclib_lines."""
    try:
        import syncedlyrics
    except ImportError:
        print("[lyrics] syncedlyrics not installed — run: pip install syncedlyrics")
        return None

    cleaned = clean_title(title)
    synced = None
    for attempt_title in ([cleaned, title] if cleaned != title else [title]):
        try:
            synced = syncedlyrics.search(f"{attempt_title} {artist}", providers=["Musixmatch"])
        except Exception as e:
            print(f"[lyrics] Musixmatch error: {e}")
            continue
        if synced:
            break

    if not synced:
        return None

    lines = []
    pattern = re.compile(r"\[(\d+):(\d+\.\d+)\](.*)")
    for raw_line in synced.splitlines():
        match = pattern.match(raw_line)
        if not match:
            continue
        minutes, seconds, text = match.groups()
        text = text.strip()
        if not text:
            continue
        start = int(minutes) * 60 + float(seconds)
        lines.append({"text": text, "start": start})

    for i, line in enumerate(lines):
        if i + 1 < len(lines):
            line["end"] = lines[i + 1]["start"]
        else:
            line["end"] = line["start"] + 6.0

    return lines if lines else None


def fetch_genius_lines_estimated(title, artist, duration_seconds, genius_token):
    """Last-resort fallback: Genius has no timestamps at all, so lines are
    spread evenly across the song's known duration. Rough, but better than
    showing nothing."""
    if not genius_token or not duration_seconds:
        return None

    try:
        import lyricsgenius
    except ImportError:
        print("[lyrics] lyricsgenius not installed — run: pip install lyricsgenius")
        return None

    cleaned = clean_title(title)
    song = None
    try:
        genius = lyricsgenius.Genius(genius_token)
        genius.verbose = False
        genius.remove_section_headers = True
        for attempt_title in ([cleaned, title] if cleaned != title else [title]):
            song = genius.search_song(attempt_title, artist)
            if song:
                break
    except Exception as e:
        print(f"[lyrics] Genius error: {e}")
        return None

    if not song or not song.lyrics:
        return None

    raw_lines = [l.strip() for l in song.lyrics.splitlines() if l.strip()]
    # Drop the leading "Title Lyrics" header line Genius usually includes
    if raw_lines and "lyrics" in raw_lines[0].lower():
        raw_lines = raw_lines[1:]

    if not raw_lines:
        return None

    step = duration_seconds / len(raw_lines)
    lines = []
    for i, text in enumerate(raw_lines):
        start = round(i * step, 2)
        end = round((i + 1) * step, 2)
        lines.append({"text": text, "start": start, "end": end})

    return lines


def get_lines_with_fallback(title, artist, duration_seconds=None, genius_token=None,
                             track_id=None, sp_dc_cookie=None):
    """Tries Spotify -> LRCLIB -> Musixmatch -> Genius (estimated), in that order."""
    lines = fetch_spotify_lyrics_lines(track_id, sp_dc_cookie)
    if lines:
        print(f"[lyrics] Source: Spotify ({len(lines)} lines)")
        return lines

    lines = fetch_lrclib_lines(title, artist)
    if lines:
        print(f"[lyrics] Source: LRCLIB ({len(lines)} lines)")
        return lines

    lines = fetch_musixmatch_lines(title, artist)
    if lines:
        print(f"[lyrics] Source: Musixmatch ({len(lines)} lines)")
        return lines

    lines = fetch_genius_lines_estimated(title, artist, duration_seconds, genius_token)
    if lines:
        print(f"[lyrics] Source: Genius, estimated timing ({len(lines)} lines)")
        return lines

    print(f"[lyrics] No lyrics found anywhere for '{title}' by '{artist}'")
    return None


# ============================================================
# STEP 2: DOWNLOAD AUDIO (yt-dlp)
# ============================================================

def download_audio(title, artist, key):
    os.makedirs(AUDIO_DIR, exist_ok=True)
    out_path = _audio_path(key)
    if os.path.exists(out_path):
        return out_path

    query = f"ytsearch1:{title} {artist} audio"
    out_template = out_path.replace(".wav", "") + ".%(ext)s"

    cmd = [
        "yt-dlp",
        "-x", "--audio-format", "wav",
        "--audio-quality", "0",
        "-o", out_template,
        query,
    ]

    print(f"[yt-dlp] downloading audio for '{title}' by '{artist}'...")
    result = subprocess.run(cmd, capture_output=True, text=True)

    if result.returncode != 0 or not os.path.exists(out_path):
        print("[yt-dlp] failed:")
        print(result.stderr[-1000:])
        return None

    return out_path


# ============================================================
# STEP 3: FORCED ALIGNMENT (Pure wav2vec2, NO VAD/Pyannote)
# ============================================================

def align_words(audio_path, lines):
    model_a, metadata = _get_align_model()
    audio = whisperx.load_audio(audio_path)

    segments = [
        {
            "text": line["text"],
            "start": max(0.0, line["start"] - ALIGN_PAD_START),
            "end": line["end"] + ALIGN_PAD_END,
        }
        for line in lines
    ]

    print("[whisperx] aligning lyrics to audio (this can take a minute)...")
    result = whisperx.align(segments, model_a, metadata, audio, DEVICE)

    words = []
    for seg in result.get("segments", []):
        for w in seg.get("words", []):
            if "start" not in w or "end" not in w:
                continue
            original = w["word"]
            romanized = unidecode(original).strip()
            display_word = romanized if romanized else original
            display_word = to_sentence_case(display_word)

            words.append({
                "word": display_word,
                "original": original,
                "start": round(w["start"], 3),
                "end": round(w["end"], 3),
            })

    return words


def smooth_word_timings(words, min_dur=MIN_WORD_DUR, max_dur=MAX_WORD_DUR):
    """Fast songs occasionally produce near-zero or absurdly long word spans
    when the aligner loses confidence. This clamps those outliers using
    the surrounding words' timing instead of trusting the bad value."""
    for i, w in enumerate(words):
        dur = w["end"] - w["start"]
        if dur < min_dur or dur > max_dur:
            prev_end = words[i - 1]["end"] if i > 0 else w["start"]
            next_start = words[i + 1]["start"] if i + 1 < len(words) else w["end"]
            span = max(next_start - prev_end, min_dur)
            mid = prev_end + span / 2
            half = min(span / 2, max_dur / 2)
            w["start"], w["end"] = round(mid - half, 3), round(mid + half, 3)
    return words


# ============================================================
# MAIN ENTRY POINT
# ============================================================

def get_word_timings(title, artist, duration_seconds=None, genius_token=None,
                      track_id=None, sp_dc_cookie=None):
    key = _song_key(title, artist)
    cache_file = _cache_path(key)

    if os.path.exists(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if data:
                    print(f"[lyrics] using cached word timings: {cache_file}")
                    return data
        except Exception:
            pass

    lines = get_lines_with_fallback(title, artist, duration_seconds, genius_token,
                                     track_id, sp_dc_cookie)
    if not lines:
        return None

    audio_path = download_audio(title, artist, key)
    if not audio_path:
        return None

    try:
        words = align_words(audio_path, lines)
        words = smooth_word_timings(words)
    except Exception as e:
        print(f"[whisperx] alignment failed: {e}")
        return None

    if not words:
        return None

    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(cache_file, "w", encoding="utf-8") as f:
        json.dump(words, f, indent=2, ensure_ascii=False)

    print(f"[lyrics] cached {len(words)} word timings -> {cache_file}")
    return words


# ============================================================
# WORD RETRIEVAL (Holds last word, no line bouncing)
# ============================================================

def get_current_word(word_timings, position_seconds):
    """
    Returns the active word, or holds the most recently spoken word
    across small pauses so playback does not flicker back to line mode.

    Prefers the original (native-script) text over the Latin transliteration —
    the ESP32 can now render Devanagari/Bengali directly via the bitmap path,
    so there's no reason to show the romanized version anymore.
    """
    if not word_timings:
        return None

    def pick(w):
        return w.get("original") or w["word"]

    if position_seconds < word_timings[0]["start"]:
        return None

    last_spoken = None
    for w in word_timings:
        if w["start"] <= position_seconds <= w["end"]:
            return pick(w)
        if w["start"] <= position_seconds:
            last_spoken = pick(w)
        else:
            break

    return last_spoken