"""PlaylistHelper: turn a streaming playlist link into an M3U of local files
found in your DJ libraries (VirtualDJ, Serato, rekordbox).

Supported: Spotify, Deezer, Apple Music, YouTube Music / YouTube playlists.
"""
from __future__ import annotations

import difflib
import io
import json
import os
import re
import string
import sys
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlparse

import requests

# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

AUDIO_EXTS = {".mp3", ".flac", ".wav", ".m4a", ".aac", ".ogg", ".aif", ".aiff",
              ".wma", ".alac", ".opus", ".mp4"}


@dataclass
class Track:
    """A track from a streaming playlist."""
    artist: str
    title: str
    duration: float | None = None

    def label(self) -> str:
        return f"{self.artist} - {self.title}" if self.artist else self.title


@dataclass
class Song:
    """A music file from one or more DJ libraries."""
    path: str
    author: str
    title: str
    remix: str
    length: float | None
    plays: dict[str, int]  # play count per library, e.g. {"VirtualDJ": 12, "Serato": 3}
    # derived, filled in by finalize()
    base_title: str = ""
    remix_key: str = ""
    artist_parts: list[str] = field(default_factory=list)
    title_keys: set[str] = field(default_factory=set)

    @property
    def playcount(self) -> int:
        return sum(self.plays.values())

    def merge(self, other: Song) -> None:
        """Fold in the same file from another library: plays add up across libraries
        (max within one library, since a file can be listed in two of its databases)."""
        for src, n in other.plays.items():
            self.plays[src] = max(self.plays.get(src, 0), n)
        changed = False
        for attr in ("author", "title", "remix", "length"):
            if not getattr(self, attr) and getattr(other, attr):
                setattr(self, attr, getattr(other, attr))
                changed = True
        if changed:
            self.finalize()

    def display(self) -> str:
        if self.author and self.title:
            return f"{self.author} - {self.title}"
        return os.path.splitext(os.path.basename(self.path))[0]

    def finalize(self) -> None:
        stem = os.path.splitext(os.path.basename(self.path))[0].replace("_", " ")
        file_artist, file_title = split_filename(stem)
        title = self.title or file_title
        author = self.author or file_artist
        self.base_title = base_title(title)
        # VirtualDJ fills Remix from any bracket text (e.g. "Album Version", "www.site.com"),
        # so classify it like a title qualifier instead of trusting it as-is.
        self.remix_key = remix_key(f"{title} ({self.remix})" if self.remix else title)
        self.artist_parts = split_artists(author)
        if self.author and file_artist:
            self.artist_parts += [a for a in split_artists(file_artist) if a not in self.artist_parts]
        self.title_keys = {k for k in (self.base_title, base_title(file_title)) if k}


# ---------------------------------------------------------------------------
# Text normalisation
# ---------------------------------------------------------------------------

NOISE_WORDS = ("remaster", "radio edit", "official", "explicit", "clean", "video",
               "audio", "lyric", "single version", "album version", "mono", "stereo",
               " hq", " hd", "visualizer", "bonus track", "original mix", "deluxe")
MIX_WORDS = ("remix", "mix", "edit", "flip", "rework", "version", "dub", "bootleg",
             "vip", "refix", "redo", "blend", "instrumental", "acapella", "live", "riddim",
             "intro", "extended")
FEAT_RE = re.compile(r"\b(feat\.?|ft\.?|featuring|with)\s+.*$", re.I)
BRACKET_RE = re.compile(r"[\(\[\{]([^\)\]\}]*)[\)\]\}]")
DASH_SUFFIX_RE = re.compile(r"\s+-\s+(.*)$")
PUNCT_TABLE = str.maketrans({c: " " for c in string.punctuation + "’‘“”–—…"})


def strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def normalize(s: str) -> str:
    s = strip_accents(s or "").lower().replace("&", " and ")
    s = s.translate(PUNCT_TABLE)
    return " ".join(s.split())


def _qualifiers(title: str) -> tuple[str, list[str]]:
    """Split a title into its core and qualifier segments (brackets, ' - xxx' suffix)."""
    quals = BRACKET_RE.findall(title)
    core = BRACKET_RE.sub(" ", title)
    m = DASH_SUFFIX_RE.search(core)
    if m:
        quals.append(m.group(1))
        core = core[:m.start()]
    return core, quals


def base_title(title: str) -> str:
    core, _ = _qualifiers(title or "")
    core = FEAT_RE.sub("", core)
    return normalize(core)


def remix_key(title: str) -> str:
    """Normalized remix/version description in a title, '' if it is the original."""
    _, quals = _qualifiers(title or "")
    keep = []
    for q in quals:
        ql = " " + q.lower()
        if any(w in ql for w in NOISE_WORDS) or re.match(r"\s*(feat|ft|featuring|with)\b", q, re.I):
            continue
        if any(w in ql for w in MIX_WORDS):
            keep.append(q)
    return normalize(" ".join(keep))


def split_artists(s: str) -> list[str]:
    s = strip_accents(s or "").lower()
    parts = re.split(r",|;|/|&|\+|\band\b|\bfeat\.?|\bft\.?|\bfeaturing\b|\bvs\.?|\bx\b|\bwith\b", s)
    out = []
    for p in parts:
        n = normalize(p)
        if n.startswith("the "):
            n = n[4:]
        if n and n not in out:
            out.append(n)
    return out


def split_filename(stem: str) -> tuple[str, str]:
    """Guess (artist, title) from a filename like '05 - Artist - Title'."""
    sep = r"\s+-\s+" if " - " in stem else r"-"  # bare hyphens only for 'artist-title' style names
    parts = [p.strip() for p in re.split(sep, stem) if p.strip()]
    while parts and re.fullmatch(r"\d{1,3}", parts[0]):
        parts.pop(0)
    if len(parts) >= 2:
        return parts[0], " - ".join(parts[1:])
    return "", parts[0] if parts else stem


def ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


# ---------------------------------------------------------------------------
# Library discovery (Windows drive letters, macOS volumes)
# ---------------------------------------------------------------------------

if os.name == "nt":
    import ctypes
    import winreg

    # Don't let Windows pop up "insert a disk" dialogs when probing empty card readers.
    ctypes.windll.kernel32.SetErrorMode(0x0001)  # SEM_FAILCRITICALERRORS


def volume_roots() -> list[str]:
    """Roots of every mounted drive: C:\\, D:\\ ... on Windows, / and /Volumes/* on macOS."""
    if os.name == "nt":
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        return [f"{c}:\\" for i, c in enumerate(string.ascii_uppercase)
                if mask >> i & 1 and os.path.isdir(f"{c}:\\")]
    roots = ["/"]
    if os.path.isdir("/Volumes"):
        roots += [os.path.join("/Volumes", v) for v in sorted(os.listdir("/Volumes"))
                  if not os.path.islink(os.path.join("/Volumes", v))]  # boot disk is a symlink
    return roots


def volume_root_of(path: str) -> str:
    if os.name == "nt":
        return os.path.splitdrive(os.path.abspath(path))[0] + "\\"
    m = re.match(r"(/Volumes/[^/]+)", path)
    return m.group(1) if m else "/"


def _existing(paths: list[str]) -> list[str]:
    out, seen = [], set()
    for p in paths:
        key = os.path.normcase(os.path.abspath(p))
        if os.path.exists(p) and key not in seen:
            seen.add(key)
            out.append(p)
    return out


def user_folders(kind: str) -> list[str]:
    """The user's Documents or Music folder(s). On Windows these are often moved
    (e.g. into OneDrive), so ask the shell instead of assuming ~/Documents."""
    home = os.path.expanduser("~")
    found = []
    if os.name == "nt":
        value = {"Documents": "Personal", "Music": "My Music"}[kind]
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion"
                                r"\Explorer\User Shell Folders") as key:
                found.append(os.path.expandvars(winreg.QueryValueEx(key, value)[0]))
        except OSError:
            pass
    found.append(os.path.join(home, kind))
    return _existing(found)


def vdj_home_folders() -> list[str]:
    homes = [os.path.join(d, "VirtualDJ") for d in user_folders("Documents")]
    if sys.platform == "darwin":
        homes.append(os.path.expanduser("~/Library/Application Support/VirtualDJ"))
    return _existing(homes)


def find_databases() -> list[str]:
    return _existing([os.path.join(r, "VirtualDJ", "database.xml") for r in volume_roots()]
                     + [os.path.join(h, "database.xml") for h in vdj_home_folders()])


def find_serato_folders() -> list[str]:
    folders = ([os.path.join(r, "_Serato_") for r in volume_roots()]
               + [os.path.join(m, "_Serato_") for m in user_folders("Music")])
    return [f for f in _existing(folders) if os.path.isfile(os.path.join(f, "database V2"))]


def library_kind(path: str) -> tuple[str, str] | None:
    """Classify a library file the user picked by hand: (library name, path to load)."""
    name = os.path.basename(path).lower()
    if name == "database.xml":
        return "VirtualDJ", path
    if name == "database v2":
        return "Serato", os.path.dirname(path)
    if name == "master.db":
        return "rekordbox", os.path.dirname(path)
    return None


def rekordbox_folder() -> str | None:
    if os.name == "nt":
        p = os.path.join(os.environ.get("APPDATA", ""), "Pioneer", "rekordbox")
    else:
        p = os.path.expanduser("~/Library/Pioneer/rekordbox")
    return p if os.path.isfile(os.path.join(p, "master.db")) else None


# ---------------------------------------------------------------------------
# VirtualDJ database
# ---------------------------------------------------------------------------


INVALID_XML_RE = re.compile("[^\t\n\r\x20-퟿-�\U00010000-\U0010ffff]")
SWAPPED_RE = re.compile("￾([^\"<]*)")


def _unswap(m: re.Match) -> str:
    # VirtualDJ sometimes writes tags as byte-swapped UTF-16 (leading U+FFFE BOM).
    text = "".join(chr(((ord(c) & 0xFF) << 8) | (ord(c) >> 8)) if ord(c) <= 0xFFFF else c
                   for c in m.group(1))
    text = INVALID_XML_RE.sub("", text)
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def sanitize_xml(db_path: str) -> io.BytesIO:
    with open(db_path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    text = SWAPPED_RE.sub(_unswap, text)
    text = INVALID_XML_RE.sub("", text)
    return io.BytesIO(text.encode("utf-8"))


def load_database(db_path: str) -> list[Song]:
    try:
        return _parse_database(db_path, db_path)
    except ET.ParseError:
        # Malformed file (e.g. corrupt tag characters): clean it up and retry.
        return _parse_database(db_path, sanitize_xml(db_path))


FOREIGN_ROOT_RE = re.compile(r"^(?:[A-Za-z]:/|/Volumes/[^/]+/|/)")


def rebase(path: str, root: str) -> str:
    """Point a path from a drive's own database at where that drive is mounted now.
    Fixes drives whose letter changed (E: -> F:) or that were last used on the
    other OS ('E:\\Music\\x.mp3' <-> '/Volumes/Drive/Music/x.mp3')."""
    if path.startswith("\\\\") or os.path.normcase(path).startswith(os.path.normcase(root)):
        return path  # network share, or already on this drive
    rel = FOREIGN_ROOT_RE.sub("", path.replace("\\", "/"))
    return os.path.normpath(os.path.join(root, rel))


def _parse_database(db_path: str, source) -> list[Song]:
    root = volume_root_of(db_path)
    # A database at <drive>/VirtualDJ/database.xml only lists files on that drive.
    parent = os.path.dirname(os.path.dirname(os.path.abspath(db_path)))
    on_drive = root != "/" and os.path.normcase(os.path.join(parent, "")) == os.path.normcase(os.path.join(root, ""))
    songs = []
    for _, el in ET.iterparse(source, events=("end",)):
        if el.tag != "Song":
            continue
        path = el.get("FilePath", "")
        if path and on_drive:
            path = rebase(path, root)
        elif os.name == "nt" and path and not os.path.splitdrive(path)[0] and not path.startswith("\\\\"):
            path = root.rstrip("\\") + ("" if path.startswith("\\") else "\\") + path
        if os.path.splitext(path)[1].lower() in AUDIO_EXTS:
            tags = el.find("Tags")
            infos = el.find("Infos")
            tags = tags.attrib if tags is not None else {}
            infos = infos.attrib if infos is not None else {}
            try:
                length = float(infos["SongLength"]) if "SongLength" in infos else None
            except ValueError:
                length = None
            try:
                plays = int(infos.get("PlayCount", 0))
            except ValueError:
                plays = 0
            s = Song(path=path, author=tags.get("Author", ""), title=tags.get("Title", ""),
                     remix=tags.get("Remix", ""), length=length, plays={"VirtualDJ": plays})
            s.finalize()
            songs.append(s)
        el.clear()
    return songs


# ---------------------------------------------------------------------------
# Serato ("database V2": nested big-endian tag/length records, UTF-16 text)
# ---------------------------------------------------------------------------

SERATO_MAX_PLAYS = 100_000  # a few records hold garbage in the play-count field


def _serato_chunks(buf: bytes):
    i = 0
    while i + 8 <= len(buf):
        n = int.from_bytes(buf[i + 4:i + 8], "big")
        yield buf[i:i + 4], buf[i + 8:i + 8 + n]
        i += 8 + n


def _serato_text(b: bytes | None) -> str:
    return b.decode("utf-16-be", errors="replace").rstrip("\x00").strip() if b else ""


def _serato_length(s: str) -> float | None:
    try:  # "03:48.78" or "1:02:03.50"
        secs = 0.0
        for part in s.split(":"):
            secs = secs * 60 + float(part)
        return secs or None
    except ValueError:
        return None


def load_serato(folder: str) -> list[Song]:
    root = volume_root_of(folder)  # Serato stores paths relative to the drive it lives on
    with open(os.path.join(folder, "database V2"), "rb") as f:
        data = f.read()
    songs = []
    for tag, body in _serato_chunks(data):
        if tag != b"otrk":
            continue
        rec = dict(_serato_chunks(body))
        rel = _serato_text(rec.get(b"pfil"))
        if os.path.splitext(rel)[1].lower() not in AUDIO_EXTS:
            continue
        path = rel if os.path.isabs(rel) or os.path.splitdrive(rel)[0] else os.path.join(root, rel)
        plays = int.from_bytes(rec.get(b"utpc", b""), "big")
        s = Song(path=os.path.normpath(path), author=_serato_text(rec.get(b"tart")),
                 title=_serato_text(rec.get(b"tsng")), remix=_serato_text(rec.get(b"trmx")),
                 length=_serato_length(_serato_text(rec.get(b"tlen"))),
                 plays={"Serato": plays if plays <= SERATO_MAX_PLAYS else 0})
        s.finalize()
        songs.append(s)
    return songs


# ---------------------------------------------------------------------------
# rekordbox (encrypted master.db, read through pyrekordbox)
# ---------------------------------------------------------------------------

def load_rekordbox(folder: str) -> list[Song]:
    try:
        from pyrekordbox import MasterDatabase
    except ImportError:
        from pyrekordbox import Rekordbox6Database as MasterDatabase  # pyrekordbox < 0.4
    db = MasterDatabase(db_dir=folder)
    try:
        songs = []
        for c in db.get_content():
            path = c.FolderPath or ""
            if os.path.splitext(path)[1].lower() not in AUDIO_EXTS:
                continue
            s = Song(path=os.path.normpath(path), author=c.ArtistName or "", title=c.Title or "",
                     remix=c.RemixerName or "", length=float(c.Length) if c.Length else None,
                     plays={"rekordbox": int(c.DJPlayCount or 0)})
            s.finalize()
            songs.append(s)
        return songs
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Combined library
# ---------------------------------------------------------------------------

class Library:
    def __init__(self) -> None:
        self.songs: list[Song] = []
        self.by_title: dict[str, list[Song]] = {}
        self.titles: list[str] = []
        self.databases: list[str] = []  # "VirtualDJ: D:\VirtualDJ\database.xml (83,000 tracks)"
        self.sources: dict[str, int] = {}  # library name -> number of databases loaded
        self.errors: list[str] = []

    def load(self, extra: list[str] = ()) -> None:
        """Load every library found automatically, plus `extra` files the user picked
        (a database.xml, Serato 'database V2' or rekordbox master.db)."""
        loaders = {"VirtualDJ": load_database, "Serato": load_serato, "rekordbox": load_rekordbox}
        jobs = [("VirtualDJ", p) for p in find_databases()]
        jobs += [("Serato", p) for p in find_serato_folders()]
        rb = rekordbox_folder()
        if rb:
            jobs.append(("rekordbox", rb))
        seen = {os.path.normcase(os.path.abspath(p)) for _, p in jobs}
        for f in extra:
            kind = library_kind(f)
            if not kind or not os.path.exists(f):
                self.errors.append(f"Library not found: {f}")
            elif os.path.normcase(os.path.abspath(kind[1])) not in seen:
                jobs.append(kind)

        merged: dict[str, Song] = {}
        for name, where in jobs:
            loader = loaders[name]
            try:
                songs = loader(where)
            except Exception as e:  # one broken library shouldn't stop the others
                self.errors.append(f"{name} ({where}): {e}")
                continue
            self.databases.append(f"{name}: {where} ({len(songs):,} tracks)")
            self.sources[name] = self.sources.get(name, 0) + 1
            for s in songs:
                key = os.path.normcase(os.path.normpath(s.path))
                if key in merged:
                    merged[key].merge(s)
                else:
                    merged[key] = s
        self.songs = list(merged.values())
        for s in self.songs:
            for k in s.title_keys:
                self.by_title.setdefault(k, []).append(s)
        self.titles = list(self.by_title)

    # -- matching -----------------------------------------------------------

    def match(self, track: Track, any_version: bool = False, exact_version: bool = False,
              exclude_dir: str | None = None, on_disk: bool = False) -> Song | None:
        """Best local file for a track. With any_version, the most-played copy wins
        even if it is a remix/edit and the playlist asks for the original (or vice versa).
        With exact_version, return None rather than fall back to another version.
        Songs inside exclude_dir, and with on_disk songs whose file is missing, are ignored
        (both used when culling a download folder)."""
        excl = os.path.join(os.path.normcase(os.path.abspath(exclude_dir)), "") if exclude_dir else None
        t_base = base_title(track.title)
        if not t_base:
            return None
        t_remix = remix_key(track.title)
        t_artists = split_artists(track.artist)

        # Also try the title with its bracketed words kept, e.g. "Song (Theme Song)".
        core, quals = _qualifiers(FEAT_RE.sub("", track.title))
        quals = [q for q in quals if not any(w in " " + q.lower() for w in NOISE_WORDS)
                 and not re.match(r"\s*(feat|ft|featuring|with)\b", q, re.I)]
        t_full = normalize(" ".join([core] + quals))
        queries = [t_base] + ([t_full] if t_full != t_base else [])

        keys: dict[str, float] = {}
        for q in queries:
            if q in self.by_title:
                keys[q] = 1.0
            for k in difflib.get_close_matches(q, self.titles, n=8, cutoff=0.85):
                keys[k] = max(keys.get(k, 0.0), ratio(q, k))

        scored: list[tuple[float, Song]] = []
        seen = set()
        for k, t_score in keys.items():
            for s in self.by_title[k]:
                if id(s) in seen:
                    continue
                seen.add(id(s))
                if excl and os.path.normcase(os.path.abspath(s.path)).startswith(excl):
                    continue
                if on_disk and not os.path.isfile(s.path):
                    continue
                a_score = artist_score(t_artists, s.artist_parts)
                if a_score < 0.85:
                    continue
                scored.append((t_score * 0.6 + a_score * 0.4, s))
        if not scored:
            return None

        # Narrow to the right version before applying the play-count rule.
        if t_remix:
            same = [(sc, s) for sc, s in scored if s.remix_key and
                    (ratio(t_remix, s.remix_key) >= 0.7 or t_remix in s.remix_key or s.remix_key in t_remix)]
        else:
            same = [(sc, s) for sc, s in scored if not s.remix_key]
        if exact_version:
            if not same:
                return None
            scored = same
        elif not any_version:
            scored = same or scored
        same_ids = {id(s) for _, s in same}

        def close_length(s: Song) -> bool:
            return bool(track.duration and s.length and abs(s.length - track.duration) <= 15)

        # On a play-count tie, the requested version still wins.
        scored.sort(key=lambda x: (x[1].playcount, id(x[1]) in same_ids, close_length(x[1]),
                                   round(x[0], 3), os.path.exists(x[1].path)), reverse=True)
        return scored[0][1]


def artist_score(src: list[str], dst: list[str]) -> float:
    if not src:
        return 1.0  # nothing to compare against (e.g. unknown artist)
    if not dst:
        return 0.0
    best = 0.0
    for a in src:
        for b in dst:
            if a == b or (len(a) > 3 and (a in b or b in a)):
                return 1.0
            best = max(best, ratio(a, b))
    return best


# ---------------------------------------------------------------------------
# Culling a download folder
# ---------------------------------------------------------------------------

def read_track(path: str) -> Track | None:
    """Artist/title of a downloaded file from its tags, falling back to an
    'Artist - Title' filename. None if no artist can be found (too risky to match)."""
    artist = title = ""
    duration = None
    try:
        import mutagen
        f = mutagen.File(path, easy=True)
        if f is not None:
            tags = f.tags or {}
            artist = ", ".join(tags.get("artist", []) or []).strip()
            title = " ".join(tags.get("title", []) or []).strip()
            duration = getattr(f.info, "length", None) or None
    except Exception:  # unreadable or unsupported tags: use the filename
        pass
    stem = os.path.splitext(os.path.basename(path))[0].replace("_", " ")
    file_artist, file_title = split_filename(stem)
    artist = artist or file_artist
    title = title or file_title
    if not artist or not title:
        return None
    return Track(artist, title, duration)


def audio_files(folder: str) -> list[str]:
    """Audio files under `folder`, including subfolders."""
    files = []
    for dirpath, dirs, names in os.walk(folder):
        dirs.sort()
        files += [os.path.join(dirpath, n) for n in sorted(names)
                  if os.path.splitext(n)[1].lower() in AUDIO_EXTS]
    return files


def find_owned(lib: Library, folder: str, progress=None) -> tuple[list[tuple[str, Song]], int]:
    """Audio files under `folder` that are already in the libraries (same version, with
    the library copy on disk and outside `folder`). Returns (matches, files scanned)."""
    files = audio_files(folder)
    owned = []
    for i, path in enumerate(files, 1):
        t = read_track(path)
        s = t and lib.match(t, exact_version=True, exclude_dir=folder, on_disk=True)
        if s:
            owned.append((path, s))
        if progress:
            progress(i, len(files))
    return owned, len(files)


# ---------------------------------------------------------------------------
# Playlist fetchers
# ---------------------------------------------------------------------------

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}
TIMEOUT = 20


class FetchError(Exception):
    pass


def _get(url: str, **kw) -> requests.Response:
    r = requests.get(url, headers=HEADERS, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r


def _html(url: str) -> str:
    return _get(url).content.decode("utf-8", errors="replace")


def fetch_playlist(url: str) -> tuple[str, list[Track], str]:
    """Return (playlist name, tracks, warning). A local folder path is read as a playlist."""
    folder = local_folder(url)
    if folder:
        return fetch_folder(folder)
    url = url.strip()
    if not re.match(r"https?://", url):
        url = "https://" + url
    host = urlparse(url).netloc.lower()
    if host in ("link.deezer.com", "deezer.page.link", "spotify.link", "spoti.fi"):
        url = _get(url, allow_redirects=True).url
        host = urlparse(url).netloc.lower()

    if "deezer.com" in host:
        return fetch_deezer(url)
    if "spotify.com" in host:
        return fetch_spotify(url)
    if "music.apple.com" in host:
        return fetch_apple(url)
    if "youtube.com" in host or "youtu.be" in host:
        return fetch_youtube(url)
    raise FetchError(f"Unsupported link: {host}")


def local_folder(text: str) -> str | None:
    """The folder named by `text` (a plain path, a quoted path as Windows' "Copy as path"
    gives, or a file:// URL), or None if it isn't an existing folder."""
    text = text.strip().strip('"\'').strip()
    if not text:
        return None
    if text.lower().startswith("file://"):
        p = urlparse(text)
        path = unquote(p.path)
        if p.netloc and p.netloc.lower() != "localhost":
            path = f"//{p.netloc}{path}"  # UNC share
        elif re.match(r"/[A-Za-z]:", path):
            path = path[1:]  # file:///C:/Music -> C:/Music
        text = path
    path = os.path.expanduser(text)
    if not os.path.isdir(path):
        return None
    return os.path.normpath(os.path.abspath(path))


def fetch_folder(folder: str) -> tuple[str, list[Track], str]:
    """Every audio file in a local folder (and its subfolders) as a playlist track."""
    tracks = []
    for path in audio_files(folder):
        t = read_track(path)
        if t is None:  # no artist: keep it so it shows under "Not found"
            t = Track("", os.path.splitext(os.path.basename(path))[0])
        tracks.append(t)
    name = os.path.basename(folder.rstrip("\\/")) or folder
    warning = "" if tracks else "No audio files in this folder."
    return name, tracks, warning


def fetch_deezer(url: str) -> tuple[str, list[Track], str]:
    m = re.search(r"/(playlist|album)/(\d+)", url)
    if not m:
        raise FetchError("Could not find a Deezer playlist or album ID in the link.")
    kind, pid = m.groups()
    info = _get(f"https://api.deezer.com/{kind}/{pid}").json()
    if "error" in info:
        raise FetchError(f"Deezer: {info['error'].get('message', info['error'])}")
    tracks = []
    nxt = f"https://api.deezer.com/{kind}/{pid}/tracks?limit=100"
    while nxt:
        page = _get(nxt).json()
        for t in page.get("data", []):
            tracks.append(Track(t.get("artist", {}).get("name", ""), t.get("title", ""), t.get("duration")))
        nxt = page.get("next")
    return info.get("title", "Deezer playlist"), tracks, ""


def fetch_spotify(url: str) -> tuple[str, list[Track], str]:
    m = re.search(r"/(playlist|album)/([A-Za-z0-9]+)", url)
    if not m:
        raise FetchError("Could not find a Spotify playlist or album ID in the link.")
    kind, pid = m.groups()
    html = _html(f"https://open.spotify.com/embed/{kind}/{pid}")
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
    if not m:
        raise FetchError("Spotify page layout not recognised (embed data missing).")
    try:
        entity = json.loads(m.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
    except (KeyError, TypeError, json.JSONDecodeError):
        raise FetchError("Spotify page layout not recognised.")
    tracks = [Track(t.get("subtitle", ""), t.get("title", ""),
                    t["duration"] / 1000 if t.get("duration") else None)
              for t in entity.get("trackList", [])]
    warning = ""
    if len(tracks) >= 100:
        warning = ("Spotify's public embed only lists the first 100 tracks; "
                   "the rest of this playlist was not checked.")
    return entity.get("name") or entity.get("title") or "Spotify playlist", tracks, warning


def fetch_apple(url: str) -> tuple[str, list[Track], str]:
    html = _html(url)
    m = re.search(r'<script[^>]*id="serialized-server-data"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        raise FetchError("Apple Music page layout not recognised.")
    data = json.loads(m.group(1))
    items: list[dict] = []
    seen = set()

    def walk(o):
        if isinstance(o, dict):
            if "title" in o and "artistName" in o and "duration" in o:
                key = o.get("id") or (o["title"], o["artistName"])
                if key not in seen:
                    seen.add(key)
                    items.append(o)
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    tracks = [Track(i.get("artistName", ""), i.get("title", ""),
                    i["duration"] / 1000 if i.get("duration") else None) for i in items]
    name = "Apple Music playlist"
    t = re.search(r'<meta property="og:title" content="([^"]*)"', html)
    if t:
        name = re.sub(r"\s+on Apple Music$", "", unescape_html(t.group(1)))
    warning = ""
    if len(tracks) in (50, 100, 300):
        warning = ("Apple Music's public page may only list part of a long playlist; "
                   "tracks beyond the first %d may not have been checked." % len(tracks))
    return name, tracks, warning


def unescape_html(s: str) -> str:
    import html
    return html.unescape(s)


def fetch_youtube(url: str) -> tuple[str, list[Track], str]:
    pid = parse_qs(urlparse(url).query).get("list", [None])[0]
    if not pid:
        raise FetchError("No playlist ID (list=...) found in the YouTube link.")
    try:
        from ytmusicapi import YTMusic
    except ImportError:
        raise FetchError("ytmusicapi is not installed. Run: pip install ytmusicapi")
    try:
        pl = YTMusic().get_playlist(pid, limit=None)
    except Exception as e:  # ytmusicapi raises a variety of errors
        raise FetchError(f"YouTube Music: {e}")
    tracks = []
    for t in pl.get("tracks", []):
        artists = ", ".join(a["name"] for a in (t.get("artists") or []) if a.get("name"))
        artists = re.sub(r"\s+-\s+Topic$", "", artists)
        title = t.get("title") or ""
        # Plain YouTube uploads are often titled "Artist - Title"
        if " - " in title and (not artists or artists.lower() in title.lower()):
            artists, title = title.split(" - ", 1)
        tracks.append(Track(artists, title, t.get("duration_seconds")))
    return pl.get("title", "YouTube playlist"), tracks, ""


# ---------------------------------------------------------------------------
# M3U
# ---------------------------------------------------------------------------

def build_m3u(results: list[tuple[Track, Song | None]], show_plays: bool = False) -> str:
    """M3U text; show_plays adds a play-count note for the on-screen preview only."""
    lines = ["#EXTM3U"]
    for _, song in results:
        if song is None:
            continue
        secs = int(round(song.length)) if song.length else -1
        plays = ""
        if show_plays:
            n = song.playcount
            plays = f"    [{n} play{'' if n == 1 else 's'}"
            used = [f"{src} {c}" for src, c in song.plays.items() if c]
            if len(used) > 1:
                plays += ": " + ", ".join(used)
            plays += "]"
        lines.append(f"#EXTINF:{secs},{song.display()}{plays}")
        lines.append(song.path)
    return "\n".join(lines) + "\n"


def safe_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip(" .")
    return name or "playlist"


# ---------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------

TRASH = "Trash" if sys.platform == "darwin" else "Recycle Bin"


def run_ui(smoke_test: bool = False) -> int:
    """Run the app. With smoke_test, show the window, wait for the libraries to load,
    then quit without any dialogs (used by --selftest to prove the GUI starts)."""
    from PySide6.QtCore import QFile, QSettings, QThread, QTimer, Qt, Signal
    from PySide6.QtGui import QFontDatabase
    from PySide6.QtWidgets import (QApplication, QCheckBox, QFileDialog, QHBoxLayout, QLabel,
                                   QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit,
                                   QProgressBar, QPushButton, QSplitter, QVBoxLayout,
                                   QWidget)

    class LoadWorker(QThread):
        done = Signal(object)

        def __init__(self, extra: list[str]):
            super().__init__()
            self.extra = extra

        def run(self):
            lib = Library()
            lib.load(self.extra)
            self.done.emit(lib)

    class GenerateWorker(QThread):
        progress = Signal(int, int)
        done = Signal(str, object, str)
        failed = Signal(str)

        def __init__(self, lib: Library, url: str, any_version: bool):
            super().__init__()
            self.lib, self.url, self.any_version = lib, url, any_version

        def run(self):
            try:
                name, tracks, warning = fetch_playlist(self.url)
            except FetchError as e:
                self.failed.emit(str(e))
                return
            except requests.RequestException as e:
                self.failed.emit(f"Network error: {e}")
                return
            except Exception as e:
                self.failed.emit(f"Unexpected error: {e!r}")
                return
            results = []
            for i, t in enumerate(tracks, 1):
                results.append((t, self.lib.match(t, self.any_version)))
                self.progress.emit(i, len(tracks))
            self.done.emit(name, results, warning)

    class CullWorker(QThread):
        progress = Signal(int, int)
        done = Signal(object, int)
        failed = Signal(str)

        def __init__(self, lib: Library, folder: str):
            super().__init__()
            self.lib, self.folder = lib, folder

        def run(self):
            try:
                owned, n = find_owned(self.lib, self.folder, self.progress.emit)
            except Exception as e:
                self.failed.emit(f"{e!r}")
                return
            self.done.emit(owned, n)

    class MainWindow(QMainWindow):
        def __init__(self):
            super().__init__()
            self.setWindowTitle("PlaylistHelper")
            self.resize(1100, 700)
            self.lib: Library | None = None
            self.playlist_name = "playlist"
            self.m3u = ""
            self.worker = None

            self.link = QLineEdit()
            self.link.setPlaceholderText("Paste a Spotify / Deezer / Apple Music / YouTube Music playlist link, or a folder path")
            self.link.returnPressed.connect(self.generate)
            self.gen_btn = QPushButton("Generate")
            self.gen_btn.setEnabled(False)
            self.gen_btn.clicked.connect(self.generate)
            self.settings = QSettings("PlaylistHelper", "PlaylistHelper")
            self.any_version = QCheckBox("Prefer most-played (any version)")
            self.any_version.setToolTip(
                "Pick the copy with the highest play count even if it is a remix or edit\n"
                "and the playlist asks for the original (or the other way round).")
            self.any_version.setChecked(self.settings.value("any_version", False, type=bool))
            self.any_version.toggled.connect(lambda on: self.settings.setValue("any_version", on))
            top = QHBoxLayout()
            top.addWidget(self.link, 1)
            top.addWidget(self.any_version)
            top.addWidget(self.gen_btn)

            self.cull_dir = QLineEdit(self.settings.value("cull_dir", "", type=str))
            self.cull_dir.setReadOnly(True)
            self.cull_dir.setPlaceholderText("Folder of downloaded songs")
            browse_btn = QPushButton("Browse…")
            browse_btn.clicked.connect(self.pick_cull_dir)
            self.cull_btn = QPushButton("Remove songs I already have")
            self.cull_btn.setToolTip(
                "Move every song in this folder (and its subfolders) that is already in your\n"
                "DJ libraries to the " + TRASH + ". You get a list to confirm first.")
            self.cull_btn.setEnabled(False)
            self.cull_btn.clicked.connect(self.cull)
            self.culler = None
            cull_row = QHBoxLayout()
            cull_row.addWidget(QLabel("Download folder"))
            cull_row.addWidget(self.cull_dir, 1)
            cull_row.addWidget(browse_btn)
            cull_row.addWidget(self.cull_btn)

            mono = QFontDatabase.systemFont(QFontDatabase.FixedFont)
            self.preview = QPlainTextEdit(readOnly=True)
            self.preview.setFont(mono)
            self.preview.setLineWrapMode(QPlainTextEdit.NoWrap)
            self.preview.setPlaceholderText("M3U preview will appear here")
            self.missing = QPlainTextEdit(readOnly=True)
            self.missing.setPlaceholderText("Songs not found in your DJ libraries")

            left = QWidget(); ll = QVBoxLayout(left); ll.setContentsMargins(0, 0, 0, 0)
            ll.addWidget(QLabel("Playlist preview")); ll.addWidget(self.preview)
            right = QWidget(); rl = QVBoxLayout(right); rl.setContentsMargins(0, 0, 0, 0)
            self.missing_label = QLabel("Not found")
            rl.addWidget(self.missing_label); rl.addWidget(self.missing)
            split = QSplitter(Qt.Horizontal)
            split.addWidget(left); split.addWidget(right)
            split.setSizes([770, 330])

            self.save_btn = QPushButton("Save Playlist")
            self.save_btn.setEnabled(False)
            self.save_btn.clicked.connect(self.save)
            self.add_btn = QPushButton("Add library…")
            self.add_btn.setToolTip("Pick a VirtualDJ database.xml, Serato 'database V2' or rekordbox master.db\n"
                                    "that wasn't found automatically. It is remembered for next time.")
            self.add_btn.clicked.connect(self.add_library)
            self.status = QLabel("Loading DJ libraries…")
            self.bar = QProgressBar(); self.bar.setMaximumWidth(200); self.bar.setRange(0, 0)
            bottom = QHBoxLayout()
            bottom.addWidget(self.save_btn)
            bottom.addWidget(self.status, 1)
            bottom.addWidget(self.bar)
            bottom.addWidget(self.add_btn)

            root = QWidget(); lay = QVBoxLayout(root)
            lay.addLayout(top); lay.addLayout(cull_row); lay.addWidget(split, 1); lay.addLayout(bottom)
            self.setCentralWidget(root)
            self.load_libraries()

        def extra_libraries(self) -> list[str]:
            return [p for p in (self.settings.value("extra_libraries", [], type=list) or []) if p]

        def load_libraries(self):
            self.gen_btn.setEnabled(False)
            self.add_btn.setEnabled(False)
            self.cull_btn.setEnabled(False)
            self.status.setText("Loading DJ libraries…")
            self.bar.setRange(0, 0); self.bar.show()
            self.loader = LoadWorker(self.extra_libraries())
            self.loader.done.connect(self.on_loaded)
            self.loader.start()

        def add_library(self):
            path, _ = QFileDialog.getOpenFileName(
                self, "Add DJ library", os.path.expanduser("~"),
                "DJ library (database.xml database*V2 master.db);;All files (*)")
            if not path:
                return
            if not library_kind(path):
                QMessageBox.warning(self, "Not a DJ library",
                                    "Choose a VirtualDJ database.xml, a Serato 'database V2' file "
                                    "(inside a _Serato_ folder) or a rekordbox master.db.")
                return
            extra = self.extra_libraries()
            if path not in extra:
                self.settings.setValue("extra_libraries", extra + [path])
            self.load_libraries()

        def on_loaded(self, lib: Library):
            self.lib = lib
            self.bar.hide()
            self.add_btn.setEnabled(True)
            parts = ", ".join(f"{name} ×{n}" if n > 1 else name for name, n in lib.sources.items())
            msg = f"Loaded {len(lib.songs):,} tracks from {parts or 'no libraries'}"
            self.status.setText(msg)
            self.status.setToolTip("\n".join(lib.databases + lib.errors))
            self.gen_btn.setEnabled(bool(lib.songs))
            self.update_cull_btn()
            if smoke_test:
                QTimer.singleShot(500, QApplication.instance().quit)
                return
            if lib.errors:
                QMessageBox.warning(self, "Database errors", "\n".join(lib.errors))
            if not lib.songs:
                QMessageBox.warning(self, "No libraries",
                                    "No VirtualDJ, Serato or rekordbox library with music files was found.\n\n"
                                    "If your library is somewhere unusual, use “Add library…”.")

        def generate(self):
            url = self.link.text().strip()
            if not url or not self.lib or (self.worker and self.worker.isRunning()):
                return
            self.gen_btn.setEnabled(False)
            self.save_btn.setEnabled(False)
            self.status.setText("Reading folder…" if local_folder(url) else "Fetching playlist…")
            self.bar.setRange(0, 0); self.bar.show()
            self.worker = GenerateWorker(self.lib, url, self.any_version.isChecked())
            self.worker.progress.connect(self.on_progress)
            self.worker.done.connect(self.on_done)
            self.worker.failed.connect(self.on_failed)
            self.worker.start()

        def on_progress(self, i, n):
            self.bar.setRange(0, n); self.bar.setValue(i)
            self.status.setText(f"Matching {i}/{n}…")

        def on_done(self, name, results, warning):
            self.playlist_name = name
            self.m3u = build_m3u(results)
            missing = [t.label() for t, s in results if s is None]
            found = len(results) - len(missing)
            self.preview.setPlainText(build_m3u(results, show_plays=True))
            text = "\n".join(missing)
            if warning:
                text = f"⚠ {warning}\n\n{text}"
            self.missing.setPlainText(text)
            self.missing_label.setText(f"Not found ({len(missing)})")
            self.status.setText(f"{name}: {found}/{len(results)} matched")
            self.bar.hide()
            self.gen_btn.setEnabled(True)
            self.save_btn.setEnabled(found > 0)

        def on_failed(self, msg):
            self.bar.hide()
            self.status.setText("Failed")
            self.gen_btn.setEnabled(True)
            QMessageBox.critical(self, "Could not load playlist", msg)

        def save_folder(self) -> str:
            # A packaged Mac app starts in "/", so never fall back to the working directory.
            last = self.settings.value("save_dir", "", type=str)
            candidates = [last] + [os.path.join(h, "Playlists") for h in vdj_home_folders()]
            candidates += user_folders("Music") + [os.path.expanduser("~")]
            return next(d for d in candidates if d and os.path.isdir(d))

        def save(self):
            path, _ = QFileDialog.getSaveFileName(
                self, "Save playlist",
                os.path.join(self.save_folder(), safe_filename(self.playlist_name) + ".m3u"),
                "M3U playlist (*.m3u *.m3u8)")
            if not path:
                return
            try:
                with open(path, "w", encoding="utf-8-sig", newline="\r\n" if os.name == "nt" else "\n") as f:
                    f.write(self.m3u)
            except OSError as e:
                QMessageBox.critical(self, "Save failed", str(e))
                return
            self.settings.setValue("save_dir", os.path.dirname(path))
            self.status.setText(f"Saved {path}")

        # -- culling a download folder ---------------------------------------

        def update_cull_btn(self):
            busy = bool(self.culler and self.culler.isRunning())
            self.cull_btn.setEnabled(bool(self.lib and self.lib.songs and self.cull_dir.text()
                                          and not busy))

        def pick_cull_dir(self):
            start = self.cull_dir.text() if os.path.isdir(self.cull_dir.text()) else os.path.expanduser("~")
            folder = QFileDialog.getExistingDirectory(self, "Choose download folder", start)
            if not folder:
                return
            folder = os.path.normpath(folder)
            self.cull_dir.setText(folder)
            self.settings.setValue("cull_dir", folder)
            self.update_cull_btn()

        def cull(self):
            folder = self.cull_dir.text()
            if not self.lib or (self.culler and self.culler.isRunning()):
                return
            if not os.path.isdir(folder):
                QMessageBox.warning(self, "Folder not found", f"{folder}\n\ndoes not exist.")
                return
            self.status.setText("Checking download folder…")
            self.bar.setRange(0, 0); self.bar.show()
            self.culler = CullWorker(self.lib, folder)
            self.culler.progress.connect(self.on_cull_progress)
            self.culler.done.connect(self.on_cull_done)
            self.culler.failed.connect(self.on_cull_failed)
            self.culler.start()
            self.update_cull_btn()

        def on_cull_progress(self, i, n):
            self.bar.setRange(0, n); self.bar.setValue(i)
            self.status.setText(f"Checking download folder {i}/{n}…")

        def on_cull_failed(self, msg):
            self.bar.hide()
            self.status.setText("Failed")
            self.update_cull_btn()
            QMessageBox.critical(self, "Could not check folder", msg)

        def on_cull_done(self, owned, n):
            self.bar.hide()
            self.update_cull_btn()
            folder = self.culler.folder
            if not owned:
                msg = (f"None of the {n} songs in this folder are already in your libraries." if n
                       else "There are no audio files in this folder.")
                self.status.setText(msg)
                QMessageBox.information(self, "Nothing to remove", msg)
                return
            lines = []
            for path, s in owned:
                plays = f" [{s.playcount} plays]" if s.playcount else ""
                lines.append(f"{os.path.relpath(path, folder)}\n    → {s.path}{plays}")
            box = QMessageBox(QMessageBox.Question, "Remove songs you already have",
                              f"{len(owned)} of {n} songs in this folder are already in your libraries.\n\n"
                              f"Move them to the {TRASH}?",
                              QMessageBox.Yes | QMessageBox.Cancel, self)
            box.setDetailedText("\n".join(lines))
            box.setDefaultButton(QMessageBox.Cancel)
            if box.exec() != QMessageBox.Yes:
                self.status.setText("Nothing removed")
                return
            failed = [p for p, _ in owned if not QFile.moveToTrash(p)]
            moved = len(owned) - len(failed)
            self.status.setText(f"Moved {moved} song{'s' * (moved != 1)} to the {TRASH}")
            if failed:
                QMessageBox.warning(self, "Some files were not moved",
                                    f"These could not be moved to the {TRASH}:\n\n" + "\n".join(failed))

    app = QApplication(sys.argv)
    w = MainWindow()
    w.show()
    if smoke_test:  # on_loaded() quits; this catches libraries that never finish loading
        QTimer.singleShot(180_000, lambda: app.exit(1))
    return app.exec()


def log_file_path() -> str:
    """Per-user crash log: the windowed app has no console to show errors in."""
    if sys.platform == "darwin":
        folder = os.path.expanduser("~/Library/Logs")
    elif os.name == "nt":
        folder = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "PlaylistHelper")
    else:
        folder = os.path.expanduser("~/.cache/PlaylistHelper")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "PlaylistHelper.log")


def run_logged() -> int:
    """run_ui(), with Python errors and native crashes written to the log file."""
    import faulthandler
    import traceback
    try:
        path = log_file_path()
        log = open(path, "w", encoding="utf-8")
    except OSError:
        return run_ui()
    faulthandler.enable(log)

    def write_error(exc_type, exc, tb) -> None:
        log.write("".join(traceback.format_exception(exc_type, exc, tb)) + "\n")
        log.flush()
        if sys.stderr:
            traceback.print_exception(exc_type, exc, tb)

    sys.excepthook = write_error  # errors in Qt slots and threads end up here
    try:
        return run_ui()
    except Exception:
        write_error(*sys.exc_info())
        try:
            from PySide6.QtWidgets import QApplication, QMessageBox
            app = QApplication.instance() or QApplication(sys.argv)
            QMessageBox.critical(None, "PlaylistHelper", f"PlaylistHelper could not start.\n\nDetails: {path}")
        except Exception:
            pass
        return 1


def self_test(report_path: str | None) -> int:
    """Headless check that a (packaged) build works on this machine: bundled modules
    import, libraries load, HTTPS works and matching runs. Used by the GitHub build."""
    lines, ok = [], True

    def log(msg: str) -> None:
        lines.append(msg)

    for mod in ("PySide6.QtWidgets", "requests", "ytmusicapi", "pyrekordbox", "sqlcipher3", "mutagen"):
        try:
            __import__(mod)
            log(f"ok    import {mod}")
        except Exception as e:
            ok = False
            log(f"FAIL  import {mod}: {e!r}")
    lib = Library()
    lib.load()
    log(f"ok    libraries: {len(lib.songs):,} tracks; {lib.databases or 'none found'}; errors={lib.errors}")
    try:  # Deezer's public API is the most reliable way to prove HTTPS + certificates work
        name, tracks, _ = fetch_playlist("https://www.deezer.com/playlist/3155776842")
        results = [(t, lib.match(t)) for t in tracks]
        log(f"ok    Deezer '{name}': {len(tracks)} tracks, {sum(1 for _, s in results if s)} matched")
        build_m3u(results, show_plays=True)
    except Exception as e:
        ok = False
        log(f"FAIL  Deezer fetch: {e!r}")
    try:  # the real window, so a missing Qt platform plugin or a UI error fails the build
        rc = run_ui(smoke_test=True)
        if rc:
            ok = False
        log(f"{'ok  ' if rc == 0 else 'FAIL'}  GUI window opened and loaded libraries (exit {rc})")
    except Exception as e:
        ok = False
        log(f"FAIL  GUI: {e!r}")
    log("PASS" if ok else "FAILED")
    text = "\n".join(lines) + "\n"
    if report_path:
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(text)
    if sys.stdout:  # None in a windowed Windows build
        print(text, end="")
    return 0 if ok else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        i = sys.argv.index("--selftest")
        sys.exit(self_test(sys.argv[i + 1] if len(sys.argv) > i + 1 else None))
    sys.exit(run_logged())
