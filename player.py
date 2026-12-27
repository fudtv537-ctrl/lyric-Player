"""
Lyrics Player — синхронные субтитры для текущей играющей музыки.
Окно всегда поверх остальных (Win32 HWND_TOPMOST).

Источники текстов:
  1) LRCLib (lrclib.net) — точный + поиск
  2) NetEase Cloud Music (неофициальный API) — фолбэк, широкое покрытие

Управление:
    - Перетаскивание мышью — двигать окно
    - ПКМ — контекстное меню
    - ESC — выход, H — скрыть, + / - — сдвиг синхронизации
    - T — переключить «клики насквозь»
"""

import asyncio
import time
import re
import threading
import ctypes
from ctypes import wintypes

import requests
import tkinter as tk

try:
    from winrt.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as MediaManager,
    )
except ImportError:
    raise SystemExit(
        "Не хватает зависимостей. Выполни:\n"
        "  pip install winrt-Windows.Media.Control winrt-Windows.Foundation requests"
    )


# ================== НАСТРОЙКИ ==================
CONFIG = {
    "poll_interval": 0.5,
    "ui_refresh_ms": 100,
    "topmost_reassert_ms": 500,
    "debug": False,
    "verbose_fetch": True,          # True — печатать, что пробуется в fetch_lyrics
    "window": {"x": 100, "y": 700, "w": 700, "h": 150},
    "alpha": 0.85,
    "colors": {"bg": "black", "current": "white", "side": "#555555"},
    "fonts": {"current": ("Arial", 22, "bold"), "side": ("Arial", 14)},
}


# ================== WIN32: УДЕРЖАНИЕ ОКНА НАВЕРХУ ==================
user32 = ctypes.windll.user32

HWND_TOPMOST = -1
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
GA_ROOT = 2

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020

try:
    _SetWindowLongPtr = user32.SetWindowLongPtrW
except AttributeError:
    _SetWindowLongPtr = user32.SetWindowLongW

_SetWindowLongPtr.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
_SetWindowLongPtr.restype = ctypes.c_void_p


def get_root_hwnd(child_hwnd):
    parent = user32.GetAncestor(child_hwnd, GA_ROOT)
    return parent if parent else child_hwnd


def force_topmost(hwnd):
    user32.SetWindowPos(
        hwnd, HWND_TOPMOST, 0, 0, 0, 0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
    )


def set_click_through(hwnd, enabled):
    ex = _SetWindowLongPtr(hwnd, GWL_EXSTYLE, None)
    if ex is None:
        return
    if enabled:
        ex = ex | WS_EX_LAYERED | WS_EX_TRANSPARENT
    else:
        ex = ex & ~WS_EX_TRANSPARENT
    _SetWindowLongPtr(hwnd, GWL_EXSTYLE, ctypes.c_void_p(ex))


# ================== ПАРСЕР LRC ==================
def parse_lrc(lrc_text):
    lines = []
    for line in lrc_text.split("\n"):
        line = line.strip()
        if not line:
            continue
        timestamps = []
        rest = line
        while True:
            m = re.match(r"\[(\d+):(\d+)\.(\d+)\]", rest)
            if not m:
                break
            minutes, seconds, ms = m.groups()
            t = int(minutes) * 60 + int(seconds) + int(ms.ljust(3, "0")[:3]) / 1000
            timestamps.append(t)
            rest = rest[m.end():]
        if timestamps and rest.strip():
            for t in timestamps:
                lines.append((t, rest.strip()))
    lines.sort()
    return lines


# ================== ОЧИСТКА И ПАРСИНГ TITLE ==================
_BRACKET_NOISE = re.compile(
    r"\s*[\(\[\{][^\)\]\}]*(?:"
    r"official|video|audio|lyric|mv|m/v|hd|4k|1080p|720p|"
    r"visuali[sz]er|music\s*video|remaster|remastered|"
    r"explicit|clean|radio\s*edit|acoustic|instrumental|"
    r"slowed|reverb|sped\s*up|nightcore|8d|bass\s*boost|"
    r"live\s*at|live\s*performance|live\s*version|"
    r"prod\.?\s*by|prod\s*by|"
    r"color\s*coded|censored|uncensored|"
    r"short\s*version|extended|full\s*version"
    r")[^\)\]\}]*[\)\]\}]",
    flags=re.IGNORECASE,
)

_FEAT = re.compile(
    r"\s*(?:feat\.?|ft\.?|featuring)\s+[^\(\[\{]+?(?:\s*[\(\[\{][^\)\]\}]*[\)\]\}])?(?=\s*[-–—]|$|\s*[\(\[\{])",
    flags=re.IGNORECASE,
)

# YouTube-клипы с «Artist - Song»: разделители, которые реально встречаются
_DASH_SPLIT = re.compile(r"\s+[-–—]\s+", flags=re.UNICODE)


def _clean_title(title):
    """Снять шум с YouTube-названия."""
    t = title or ""
    t = re.sub(r"\s*-\s*YouTube$", "", t, flags=re.IGNORECASE).strip()
    prev = None
    while prev != t:
        prev = t
        t = _BRACKET_NOISE.sub("", t).strip()
    t = _FEAT.sub("", t).strip()
    # Остатки вида " - ", " | "
    t = re.sub(r"\s*[\|\-–—]\s*$", "", t).strip()
    t = re.sub(r"^\s*[\|\-–—]\s*", "", t).strip()
    return t


def _parse_title_artist(title, artist):
    """YouTube-клипы часто 'Artist - Song'. Попробуем распилить."""
    if not title:
        return ("", artist or "")
    m = _DASH_SPLIT.split(title, maxsplit=1)
    if len(m) == 2:
        left, right = m[0].strip(), m[1].strip()
        # Классический случай: слева артист, справа песня
        if left and right:
            return (right, left)
    return (title.strip(), (artist or "").strip())


# ================== LRCLIB ==================
def _fetch_lrclib_exact(title, artist, duration):
    if not duration or not title or not artist:
        return None
    try:
        r = requests.get(
            "https://lrclib.net/api/get",
            params={"track_name": title, "artist_name": artist, "duration": int(duration)},
            timeout=5,
        )
        if r.status_code == 200:
            data = r.json()
            if data.get("syncedLyrics"):
                return data["syncedLyrics"]
    except Exception:
        pass
    return None


def _fetch_lrclib_search(query, duration=None):
    if not query:
        return None
    try:
        r = requests.get("https://lrclib.net/api/search", params={"q": query}, timeout=5)
        if r.status_code != 200:
            return None
        results = r.json() or []
        if duration:
            results.sort(key=lambda x: abs((x.get("duration") or 0) - duration))
        for item in results:
            if item.get("syncedLyrics"):
                return item["syncedLyrics"]
    except Exception:
        pass
    return None


# ================== NETEASE CLOUD MUSIC ==================
_NE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://music.163.com/",
}

def _fetch_netease_lyric(song_id):
    try:
        r = requests.get(
            "https://music.163.com/api/song/lyric",
            params={"id": song_id, "lv": -1, "kv": -1, "tv": -1},
            headers=_NE_HEADERS,
            timeout=5,
        )
        if r.status_code != 200:
            return None
        data = r.json() or {}
        lrc = (data.get("lrc") or {}).get("lyric")
        # Пустая/несинхронизированная лирика — пропускаем
        if lrc and re.search(r"\[\d+:\d+", lrc):
            return lrc
    except Exception:
        pass
    return None


def _fetch_netease(query, duration=None):
    if not query:
        return None
    try:
        r = requests.get(
            "https://music.163.com/api/search/get/web",
            params={"s": query, "type": 1, "limit": 10, "offset": 0},
            headers=_NE_HEADERS,
            timeout=5,
        )
        if r.status_code != 200:
            return None
        data = r.json() or {}
        if data.get("code") != 200:
            return None
        songs = ((data.get("result") or {}).get("songs")) or []
        if not songs:
            return None

        # Сортировка по близости длительности (NetEase отдаёт ms)
        if duration:
            songs.sort(key=lambda s: abs((s.get("duration") or 0) / 1000 - duration))

        for song in songs[:3]:
            sid = song.get("id")
            if not sid:
                continue
            lrc = _fetch_netease_lyric(sid)
            if lrc:
                return lrc
    except Exception:
        pass
    return None


# ================== FETCH_LYRICS (оркестратор) ==================
_LYRICS_CACHE = {}   # (title_lower, artist_lower, dur_int) -> lines | None


def fetch_lyrics(title, artist, duration=None):
    cache_key = (
        (title or "").lower(),
        (artist or "").lower(),
        int(duration) if duration else 0,
    )
    if cache_key in _LYRICS_CACHE:
        return _LYRICS_CACHE[cache_key]

    verbose = CONFIG.get("verbose_fetch")
    if verbose:
        print(f"[fetch] raw: title={title!r}  artist={artist!r}  duration={duration}")

    cleaned = _clean_title(title)
    parsed_title, parsed_artist = _parse_title_artist(cleaned, artist)

    # Собираем уникальные пары (title, artist) для попыток
    queries = []
    seen = set()

    def add(t, a):
        t = (t or "").strip()
        a = (a or "").strip()
        key = (t.lower(), a.lower())
        if key in seen or (not t and not a):
            return
        seen.add(key)
        queries.append((t, a))

    add(cleaned, artist)                 # 1. чистое название + оригинальный "артист" (канал)
    add(parsed_title, parsed_artist)     # 2. разобранное "Artist - Song"
    add(cleaned, "")                     # 3. только название
    add(title, artist)                   # 4. оригинал (на случай если чистка сломала)

    if verbose:
        print(f"[fetch] cleaned={cleaned!r}  parsed=({parsed_title!r}, {parsed_artist!r})")
        print(f"[fetch] {len(queries)} queries: {queries}")

    # --- LRCLib exact ---
    for t, a in queries:
        if not t or not a:
            continue
        lrc = _fetch_lrclib_exact(t, a, duration)
        if lrc:
            if verbose: print(f"[fetch] LRCLib exact hit: {t!r} / {a!r}")
            lines = parse_lrc(lrc)
            _LYRICS_CACHE[cache_key] = lines
            return lines

    # --- LRCLib search ---
    for t, a in queries:
        q = f"{t} {a}".strip()
        if not q:
            continue
        lrc = _fetch_lrclib_search(q, duration)
        if lrc:
            if verbose: print(f"[fetch] LRCLib search hit: q={q!r}")
            lines = parse_lrc(lrc)
            _LYRICS_CACHE[cache_key] = lines
            return lines

    # --- NetEase ---
    for t, a in queries:
        q = f"{t} {a}".strip()
        if not q:
            continue
        lrc = _fetch_netease(q, duration)
        if lrc:
            if verbose: print(f"[fetch] NetEase hit: q={q!r}")
            lines = parse_lrc(lrc)
            _LYRICS_CACHE[cache_key] = lines
            return lines

    if verbose:
        print(f"[fetch] NOT FOUND for {title!r} / {artist!r}")
    _LYRICS_CACHE[cache_key] = None
    return None


# ================== СОСТОЯНИЕ ==================
class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.lyrics = None
        self.track_key = None
        self.title = ""
        self.artist = ""
        self.base_position = 0.0
        self.base_time = time.time()
        self.playing = False
        self.sync_offset = 0.0

    def get_position(self):
        with self.lock:
            pos = self.base_position + self.sync_offset
            if self.playing:
                pos += time.time() - self.base_time
            return pos

    def get_lyrics(self):
        with self.lock:
            return self.lyrics


# ================== ОПРОС МЕДИА-СЕССИИ ==================
class Poller:
    def __init__(self, state):
        self.state = state
        self._last_pos = None
        self._last_track_key = None
        self._was_playing = False
        self._debug_timer = 0.0

    async def run(self):
        while True:
            try:
                await self._poll_once()
            except Exception as e:
                print(f"[poller] {e}")
            await asyncio.sleep(CONFIG["poll_interval"])

    async def _poll_once(self):
        sessions = await MediaManager.request_async()
        session = sessions.get_current_session()
        if not session:
            with self.state.lock:
                self.state.lyrics = None
                self.state.track_key = None
                self.state.playing = False
            self._last_pos = None
            self._last_track_key = None
            self._was_playing = False
            return

        try:
            info = await session.try_get_media_properties_async()
            timeline = session.get_timeline_properties()
            playback = session.get_playback_info()
        except Exception:
            return

        title = (info.title or "").strip()
        artist = (info.artist or "").strip()
        if not title:
            return

        track_key = f"{artist}|{title}"

        if track_key != self._last_track_key:
            self._last_pos = None
            self._was_playing = False
            self._last_track_key = track_key

        need_fetch = False
        with self.state.lock:
            if track_key != self.state.track_key:
                self.state.track_key = track_key
                self.state.title = title
                self.state.artist = artist
                need_fetch = True

        if need_fetch:
            print(f"[track] {artist} — {title}")
            try:
                duration = timeline.end_time.total_seconds()
            except Exception:
                duration = None
            lyrics = fetch_lyrics(title, artist, duration)
            with self.state.lock:
                self.state.lyrics = lyrics
            print(f"         lyrics: {'OK, ' + str(len(lyrics)) + ' lines' if lyrics else 'не найдены'}")

        try:
            pos = timeline.position.total_seconds()
        except Exception:
            pos = 0.0

        is_playing = False
        try:
            is_playing = playback.playback_status == 4
        except Exception:
            pass

        now = time.time()

        pos_changed   = (self._last_pos != pos)
        state_changed = (self._was_playing != is_playing)
        first_read    = (self._last_pos is None)

        with self.state.lock:
            if not is_playing:
                self.state.base_position = pos
                self.state.base_time = now
                self.state.playing = False
            elif first_read or pos_changed or state_changed:
                self.state.base_position = pos
                self.state.base_time = now
                self.state.playing = True
            else:
                self.state.playing = True

        self._last_pos = pos
        self._was_playing = is_playing

        if CONFIG.get("debug"):
            self._debug_timer += CONFIG["poll_interval"]
            if self._debug_timer >= 2.0:
                self._debug_timer = 0.0
                extrap = self.state.get_position()
                tag = "FRESH" if (not is_playing or first_read or pos_changed or state_changed) else "STALE"
                print(
                    f"[dbg] tl.pos={pos:7.3f}  extrap={extrap:7.3f}  "
                    f"playing={is_playing!s:5}  {tag}"
                )


# ================== ОВЕРЛЕЙ ==================
class Overlay:
    def __init__(self, state):
        self.state = state
        self.root = tk.Tk()
        self._drag = None
        self._hidden = False
        self._click_through = False
        self._hwnd = None
        self._setup_ui()

    def _setup_ui(self):
        w = CONFIG["window"]
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", CONFIG["alpha"])
        self.root.configure(bg=CONFIG["colors"]["bg"])
        self.root.overrideredirect(True)
        self.root.geometry(f"{w['w']}x{w['h']}+{w['x']}+{w['y']}")

        container = tk.Frame(self.root, bg=CONFIG["colors"]["bg"])
        container.pack(fill="both", expand=True)

        self.prev_label = tk.Label(
            container, text="", fg=CONFIG["colors"]["side"],
            bg=CONFIG["colors"]["bg"], font=CONFIG["fonts"]["side"],
            wraplength=w["w"] - 40,
        )
        self.prev_label.pack(pady=(10, 0))

        self.curr_label = tk.Label(
            container, text="♪", fg=CONFIG["colors"]["current"],
            bg=CONFIG["colors"]["bg"], font=CONFIG["fonts"]["current"],
            wraplength=w["w"] - 40,
        )
        self.curr_label.pack(pady=4)

        self.next_label = tk.Label(
            container, text="", fg=CONFIG["colors"]["side"],
            bg=CONFIG["colors"]["bg"], font=CONFIG["fonts"]["side"],
            wraplength=w["w"] - 40,
        )
        self.next_label.pack(pady=(0, 10))

        for widget in (self.root, container, self.prev_label, self.curr_label, self.next_label):
            widget.bind("<Button-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._drag_move)
            widget.bind("<Button-3>", self._show_menu)

        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="Синхронизация +0.5s", command=lambda: self._sync(+0.5))
        self.menu.add_command(label="Синхронизация -0.5s", command=lambda: self._sync(-0.5))
        self.menu.add_separator()
        self.menu.add_command(label="Клики насквозь (T)", command=self._toggle_click_through)
        self.menu.add_command(label="Скрыть (H)", command=self._toggle_hide)
        self.menu.add_command(label="Выход (ESC)", command=self.root.destroy)

        self.root.bind("<Escape>", lambda e: self.root.destroy())
        self.root.bind("<KeyPress-h>", lambda e: self._toggle_hide())
        self.root.bind("<KeyPress-H>", lambda e: self._toggle_hide())
        self.root.bind("<KeyPress-t>", lambda e: self._toggle_click_through())
        self.root.bind("<KeyPress-T>", lambda e: self._toggle_click_through())
        self.root.bind("<KeyPress-plus>", lambda e: self._sync(+0.5))
        self.root.bind("<KeyPress-equal>", lambda e: self._sync(+0.5))
        self.root.bind("<KeyPress-minus>", lambda e: self._sync(-0.5))
        self.root.focus_set()

        self.root.update_idletasks()
        self.root.update()
        self._hwnd = get_root_hwnd(self.root.winfo_id())
        force_topmost(self._hwnd)

        self.root.bind("<FocusIn>",   lambda e: force_topmost(self._hwnd))
        self.root.bind("<Map>",       lambda e: force_topmost(self._hwnd))
        self.root.bind("<Configure>", lambda e: force_topmost(self._hwnd))

        self._topmost_loop()

    def _start_drag(self, e):
        self._drag = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())

    def _drag_move(self, e):
        if self._drag:
            x, y = self._drag
            self.root.geometry(f"+{e.x_root - x}+{e.y_root - y}")

    def _show_menu(self, e):
        try:
            self.menu.tk_popup(e.x_root, e.y_root)
        finally:
            self.menu.grab_release()

    def _toggle_hide(self):
        self._hidden = not self._hidden
        self.root.attributes("-alpha", 0.0 if self._hidden else CONFIG["alpha"])
        if not self._hidden and self._hwnd:
            force_topmost(self._hwnd)

    def _toggle_click_through(self):
        self._click_through = not self._click_through
        if self._hwnd:
            set_click_through(self._hwnd, self._click_through)
            if not self._click_through:
                force_topmost(self._hwnd)

    def _sync(self, delta):
        with self.state.lock:
            self.state.sync_offset += delta

    def _topmost_loop(self):
        if self._hwnd and not self._hidden:
            force_topmost(self._hwnd)
        self.root.after(CONFIG["topmost_reassert_ms"], self._topmost_loop)

    def _update(self):
        if self._hidden:
            self.root.after(CONFIG["ui_refresh_ms"], self._update)
            return

        lyrics = self.state.get_lyrics()
        pos = self.state.get_position()

        if not lyrics:
            self.curr_label.config(text="♪")
            self.prev_label.config(text="")
            self.next_label.config(text="")
        else:
            idx = -1
            for i, (t, _) in enumerate(lyrics):
                if t <= pos:
                    idx = i
                else:
                    break
            if idx >= 0:
                self.curr_label.config(text=lyrics[idx][1])
                self.prev_label.config(text=lyrics[idx - 1][1] if idx - 1 >= 0 else "")
                self.next_label.config(
                    text=lyrics[idx + 1][1] if idx + 1 < len(lyrics) else ""
                )
            else:
                self.curr_label.config(text="♪")
                self.prev_label.config(text="")
                self.next_label.config(text="")

        self.root.after(CONFIG["ui_refresh_ms"], self._update)

    def run(self):
        self._update()
        self.root.mainloop()


# ================== ТОЧКА ВХОДА ==================
def main():
    print("Lyrics Player запущен.")
    print("  • Включи музыку в браузере / Spotify / VLC")
    print("  • Окно всегда сверху. Тяни мышью, ПКМ — меню")
    print("  • ESC — выход, H — скрыть, T — клики насквозь, +/- — синхронизация")
    print()

    state = State()
    poller = Poller(state)
    overlay = Overlay(state)

    threading.Thread(target=lambda: asyncio.run(poller.run()), daemon=True).start()
    overlay.run()


if __name__ == "__main__":
    main()