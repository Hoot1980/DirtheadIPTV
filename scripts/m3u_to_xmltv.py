#!/usr/bin/env python3
"""Build an M3U playlist that contains its XMLTV EPG.

Run from any directory:

    python3 scripts/m3u_to_xmltv.py

The script lists .m3u / .m3u8 files beside itself, lets you pick one, reads the
playlist, and writes a new M3U with the XMLTV guide embedded at the top of that file.

Programme data is taken from, in order:
  1. url-tvg / x-tvg-url on the #EXTM3U header
  2. Xtream xmltv.php, when live stream URLs contain username and password
  3. A generated guide built from the channel list when no EPG source works

Channel ids in the XMLTV match each entry's tvg-id when the playlist has one,
otherwise the channel name, so the guide lines up with the channels in the M3U.
The original playlist is left unchanged. The output file is an M3U.
"""

from __future__ import annotations

import gzip
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse
from xml.sax.saxutils import escape

SCRIPT_DIR = Path(__file__).resolve().parent
PLAYLIST_SUFFIXES = {".m3u", ".m3u8"}
USER_AGENT = "DirtheadIPTV-m3u-to-xmltv/1.0"
DOWNLOAD_TIMEOUT_SEC = 60
GENERATED_HOURS = 48
PROGRAMME_MINUTES = 60

ATTR_RE = re.compile(
    r"""([A-Za-z0-9_.:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s,]+))"""
)
XTREAM_LIVE_RE = re.compile(
    r"""^(https?)://([^/]+)/live/([^/]+)/([^/]+)/(\d+)(?:\.[A-Za-z0-9]+)?(?:\?.*)?$""",
    re.IGNORECASE,
)
GET_PHP_RE = re.compile(r"""/get\.php$""", re.IGNORECASE)


@dataclass
class Channel:
    channel_id: str
    name: str
    logo: str = ""
    group: str = ""
    stream_url: str = ""


@dataclass
class Playlist:
    path: Path
    header: str
    epg_urls: list[str] = field(default_factory=list)
    channels: list[Channel] = field(default_factory=list)


def is_source_playlist(path: Path) -> bool:
    name = path.name.lower()
    return (
        path.is_file()
        and path.suffix.lower() in PLAYLIST_SUFFIXES
        and not name.endswith(".epg.m3u")
        and not name.endswith(".epg.m3u8")
        and not name.endswith(".with-epg.m3u")
        and not name.endswith(".with-epg.m3u8")
    )


def playlist_files(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    files = [path for path in folder.iterdir() if is_source_playlist(path)]
    return sorted(files, key=lambda path: path.name.lower())


def find_playlists() -> tuple[Path, list[Path]]:
    """Prefer playlists beside the script, then the current working directory."""
    script_files = playlist_files(SCRIPT_DIR)
    if script_files:
        return SCRIPT_DIR, script_files
    cwd = Path.cwd().resolve()
    if cwd != SCRIPT_DIR:
        cwd_files = playlist_files(cwd)
        if cwd_files:
            return cwd, cwd_files
    return SCRIPT_DIR, []


def choose_playlist(folder: Path, files: list[Path]) -> Path:
    if not files:
        raise SystemExit(
            f"No .m3u or .m3u8 files found in {SCRIPT_DIR} or {Path.cwd()}.\n"
            "Put the playlist in the same folder as this script and run it again."
        )
    if len(files) == 1:
        print(f"Using the only playlist in this folder: {files[0].name}")
        return files[0]

    print(f"M3U files in {folder}:")
    for index, path in enumerate(files, start=1):
        print(f"  {index}. {path.name}")

    while True:
        raw = input("Select a playlist number: ").strip()
        if raw.isdigit():
            choice = int(raw)
            if 1 <= choice <= len(files):
                return files[choice - 1]
        print(f"Enter a number from 1 to {len(files)}.")


def read_text(path: Path) -> str:
    data = path.read_bytes()
    if data.startswith(b"\x1f\x8b"):
        data = gzip.decompress(data)
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def parse_attrs(line: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in ATTR_RE.finditer(line):
        value = match.group(2)
        if value is None:
            value = match.group(3)
        if value is None:
            value = match.group(4) or ""
        attrs[match.group(1).lower()] = value.strip()
    return attrs


def header_epg_urls(header_line: str) -> list[str]:
    attrs = parse_attrs(header_line)
    urls: list[str] = []
    for key in ("url-tvg", "x-tvg-url", "tvg-url", "url-xml"):
        raw = attrs.get(key, "")
        if not raw:
            continue
        for part in re.split(r"[,\s]+", raw):
            url = part.strip()
            if url.startswith("http://") or url.startswith("https://"):
                urls.append(url)
    return urls


def channel_title(extinf: str, attrs: dict[str, str]) -> str:
    for key in ("tvg-name", "tvg-id"):
        name = attrs.get(key, "").strip()
        if name and key == "tvg-name":
            return name
    comma = extinf.rfind(",")
    if comma >= 0:
        tail = extinf[comma + 1 :].strip()
        if tail:
            return tail
    return attrs.get("tvg-name", "").strip() or "Unknown"


def unique_channel_id(preferred: str, used: set[str]) -> str:
    base = preferred.strip() or "channel"
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}.{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def parse_playlist(path: Path, text: str) -> Playlist:
    playlist = Playlist(path=path, header="")
    used_ids: set[str] = set()
    pending: dict[str, str] | None = None
    lines = text.splitlines()

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line.upper().startswith("#EXTM3U"):
            playlist.header = line
            playlist.epg_urls.extend(header_epg_urls(line))
            continue
        if line.upper().startswith("#EXTINF:"):
            attrs = parse_attrs(line)
            pending = {
                "name": channel_title(line, attrs),
                "tvg_id": attrs.get("tvg-id", "").strip(),
                "logo": attrs.get("tvg-logo", "").strip(),
                "group": attrs.get("group-title", "").strip(),
            }
            continue
        if line.startswith("#"):
            # Some playlists put the EPG URL on its own comment line.
            lowered = line.lower()
            if "url-tvg" in lowered or "x-tvg-url" in lowered:
                playlist.epg_urls.extend(header_epg_urls("#EXTM3U " + line.lstrip("#")))
            continue
        if pending is None:
            continue
        if not (line.startswith("http://") or line.startswith("https://") or line.startswith("//")):
            pending = None
            continue
        stream_url = "http:" + line if line.startswith("//") else line
        # Keep the provider tvg-id unchanged so XMLTV programme channel= values still match.
        # Names without a tvg-id get a unique id when the same name appears twice.
        if pending["tvg_id"]:
            channel_id = pending["tvg_id"]
            used_ids.add(channel_id)
        else:
            channel_id = unique_channel_id(pending["name"], used_ids)
        playlist.channels.append(
            Channel(
                channel_id=channel_id,
                name=pending["name"] or channel_id,
                logo=pending["logo"],
                group=pending["group"],
                stream_url=stream_url,
            )
        )
        pending = None

    # Preserve order, drop duplicate EPG URLs.
    seen: set[str] = set()
    ordered: list[str] = []
    for url in playlist.epg_urls:
        if url not in seen:
            seen.add(url)
            ordered.append(url)
    playlist.epg_urls = ordered
    return playlist


def xtream_xmltv_urls(channels: list[Channel]) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    for channel in channels:
        parsed = urlparse(channel.stream_url)
        user = ""
        password = ""
        origin = ""
        live = XTREAM_LIVE_RE.match(channel.stream_url)
        if live:
            scheme, host, user, password, _stream_id = live.groups()
            origin = f"{scheme}://{host}"
            user = unquote(user)
            password = unquote(password)
        elif GET_PHP_RE.search(parsed.path or ""):
            query = parse_qs(parsed.query)
            user = (query.get("username") or query.get("user") or [""])[0]
            password = (query.get("password") or query.get("pass") or [""])[0]
            if parsed.scheme and parsed.netloc and user and password:
                prefix = parsed.path[: -len("/get.php")]
                origin = f"{parsed.scheme}://{parsed.netloc}{prefix}"
        if not (origin and user and password):
            continue
        xmltv = (
            f"{origin}/xmltv.php?username={quote(user)}"
            f"&password={quote(password)}"
        )
        if xmltv not in seen:
            seen.add(xmltv)
            urls.append(xmltv)
    return urls


def download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SEC) as response:
        payload = response.read()
        encoding = (response.headers.get("Content-Encoding") or "").lower()
    if payload.startswith(b"\x1f\x8b") or encoding == "gzip" or url.lower().endswith(".gz"):
        try:
            payload = gzip.decompress(payload)
        except OSError:
            pass
    return payload


def looks_like_xmltv(payload: bytes) -> bool:
    sample = payload.lstrip()[:200].lower()
    return sample.startswith(b"<?xml") or sample.startswith(b"<tv") or b"<tv" in sample


def xmltv_channel_ids(root: ET.Element) -> set[str]:
    ids: set[str] = set()
    for channel in root.findall("channel"):
        channel_id = (channel.get("id") or "").strip()
        if channel_id:
            ids.add(channel_id)
    return ids


def filter_xmltv(
    payload: bytes,
    channels: list[Channel],
) -> tuple[bytes, int, int]:
    """Keep guide rows for playlist channels and add any channel the download omitted."""
    root = ET.fromstring(payload)
    if root.tag != "tv":
        raise ValueError("Downloaded file is not XMLTV (<tv> root missing).")

    wanted_ids = {channel.channel_id for channel in channels}
    source_ids = xmltv_channel_ids(root)
    matched = {channel_id for channel_id in wanted_ids if channel_id in source_ids}
    # If ids do not line up, keep the downloaded guide intact so listings are not thrown away.
    keep_all = not matched

    kept_programmes = 0
    for child in list(root):
        if child.tag == "channel":
            channel_id = (child.get("id") or "").strip()
            if not keep_all and channel_id not in matched:
                root.remove(child)
        elif child.tag == "programme":
            channel_id = (child.get("channel") or "").strip()
            if keep_all or channel_id in matched:
                kept_programmes += 1
            else:
                root.remove(child)

    present = xmltv_channel_ids(root)
    # Insert missing playlist channels before the first programme so the file stays readable.
    insert_at = 0
    for index, child in enumerate(list(root)):
        if child.tag == "programme":
            insert_at = index
            break
        insert_at = index + 1

    seen_missing: set[str] = set()
    for channel in channels:
        if channel.channel_id in present or channel.channel_id in seen_missing:
            continue
        seen_missing.add(channel.channel_id)
        element = ET.Element("channel", {"id": channel.channel_id})
        display = ET.SubElement(element, "display-name")
        display.text = channel.name
        if channel.logo:
            ET.SubElement(element, "icon", {"src": channel.logo})
        root.insert(insert_at, element)
        insert_at += 1
        present.add(channel.channel_id)

    xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return xml_bytes, len(xmltv_channel_ids(root)), kept_programmes


def xmltv_timestamp(moment: datetime) -> str:
    offset = moment.strftime("%z") or "+0000"
    return moment.strftime("%Y%m%d%H%M%S") + " " + offset


def generated_xmltv(channels: list[Channel], source_name: str) -> bytes:
    now = datetime.now().astimezone().replace(second=0, microsecond=0)
    start = now.replace(minute=0)
    end = start + timedelta(hours=GENERATED_HOURS)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            '<tv generator-info-name="m3u_to_xmltv" '
            f'generator-info-url="local" source-info-name="{escape(source_name)}">'
        ),
    ]
    unique_channels: list[Channel] = []
    seen_ids: set[str] = set()
    for channel in channels:
        if channel.channel_id in seen_ids:
            continue
        seen_ids.add(channel.channel_id)
        unique_channels.append(channel)

    for channel in unique_channels:
        lines.append(f'  <channel id="{escape(channel.channel_id)}">')
        lines.append(f"    <display-name>{escape(channel.name)}</display-name>")
        if channel.logo:
            lines.append(f'    <icon src="{escape(channel.logo)}" />')
        lines.append("  </channel>")

    slot = timedelta(minutes=PROGRAMME_MINUTES)
    for channel in unique_channels:
        cursor = start
        while cursor < end:
            stop = cursor + slot
            title = channel.name
            desc = "Listing generated from the M3U channel name. No provider EPG was available."
            if channel.group:
                desc = f"{channel.group}. {desc}"
            lines.append(
                "  <programme "
                f'start="{xmltv_timestamp(cursor)}" '
                f'stop="{xmltv_timestamp(stop)}" '
                f'channel="{escape(channel.channel_id)}">'
            )
            lines.append(f"    <title>{escape(title)}</title>")
            lines.append(f"    <desc>{escape(desc)}</desc>")
            if channel.group:
                lines.append(f"    <category>{escape(channel.group)}</category>")
            lines.append("  </programme>")
            cursor = stop

    lines.append("</tv>")
    lines.append("")
    return "\n".join(lines).encode("utf-8")


def redact(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.query:
        return url
    query = parse_qs(parsed.query, keep_blank_values=True)
    redacted = []
    for key, values in query.items():
        if key.lower() in {"password", "pass"}:
            redacted.append(f"{key}=***")
        else:
            for value in values:
                redacted.append(f"{key}={value}")
    return parsed._replace(query="&".join(redacted)).geturl()


def fetch_provider_xmltv(urls: list[str], channels: list[Channel]) -> tuple[bytes, str, int, int] | None:
    for url in urls:
        print(f"Trying EPG source: {redact(url)}")
        try:
            payload = download(url)
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            print(f"  Download failed: {error}")
            continue
        if not looks_like_xmltv(payload):
            print("  Response was not XMLTV.")
            continue
        try:
            filtered, channel_count, programme_count = filter_xmltv(payload, channels)
        except (ET.ParseError, ValueError) as error:
            print(f"  Could not parse XMLTV: {error}")
            continue
        if channel_count == 0 and programme_count == 0:
            print("  XMLTV contained no channels or programmes.")
            continue
        print(f"  Loaded {channel_count} channels and {programme_count} programmes.")
        return filtered, url, channel_count, programme_count
    return None


XMLTV_BEGIN = "#XMLTV-BEGIN"
XMLTV_END = "#XMLTV-END"


def output_m3u_path(playlist_path: Path) -> Path:
    return playlist_path.with_name(playlist_path.stem + ".epg" + playlist_path.suffix)


def embed_xmltv_in_m3u(source_text: str, xml_bytes: bytes) -> str:
    """Return an M3U with the XMLTV guide directly under the #EXTM3U header."""
    xml_text = xml_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    lines = source_text.splitlines()
    playlist_lines: list[str] = []
    header = '#EXTM3U x-xmltv="embedded"'
    written_header = False
    skipping_old_guide = False

    for line in lines:
        stripped = line.strip()
        if stripped == XMLTV_BEGIN:
            skipping_old_guide = True
            continue
        if skipping_old_guide:
            if stripped == XMLTV_END:
                skipping_old_guide = False
            continue
        if not written_header and stripped.upper().startswith("#EXTM3U"):
            cleaned = re.sub(
                r"""\s+(?:url-tvg|x-tvg-url|x-xmltv)\s*=\s*(?:"[^"]*"|'[^']*'|[^\s]+)""",
                "",
                stripped,
                flags=re.IGNORECASE,
            )
            header = f'{cleaned} x-xmltv="embedded"'
            written_header = True
            continue
        playlist_lines.append(line)

    out = [header, XMLTV_BEGIN]
    for xml_line in xml_text.split("\n"):
        # Comment prefix keeps XML lines from being read as stream URLs.
        out.append("#" + xml_line)
    out.append(XMLTV_END)
    out.extend(playlist_lines)
    return "\n".join(out) + "\n"


def extract_embedded_xmltv(m3u_text: str) -> str:
    collecting = False
    xml_lines: list[str] = []
    for line in m3u_text.splitlines():
        stripped = line.strip()
        if stripped == XMLTV_BEGIN:
            collecting = True
            continue
        if collecting and stripped == XMLTV_END:
            break
        if collecting:
            xml_lines.append(line[1:] if line.startswith("#") else line)
    return "\n".join(xml_lines).strip()


def build_epg(playlist_path: Path) -> Path:
    text = read_text(playlist_path)
    playlist = parse_playlist(playlist_path, text)
    if not playlist.channels:
        raise SystemExit(f"No channels found in {playlist_path.name}.")

    unique_count = len({channel.channel_id for channel in playlist.channels})
    print(
        f"Read {len(playlist.channels)} entries "
        f"({unique_count} guide channels) from {playlist_path.name}."
    )
    sources = list(playlist.epg_urls)
    for url in xtream_xmltv_urls(playlist.channels):
        if url not in sources:
            sources.append(url)

    fetched = fetch_provider_xmltv(sources, playlist.channels) if sources else None
    if fetched:
        xml_bytes, source_url, channel_count, programme_count = fetched
        print(
            f"Loaded provider EPG ({channel_count} channels, {programme_count} programmes)."
        )
        print(f"Source: {redact(source_url)}")
    else:
        if sources:
            print("No provider EPG could be loaded. Building the guide from the M3U channel list.")
        else:
            print("This playlist has no EPG URL. Building the guide from the M3U channel list.")
        xml_bytes = generated_xmltv(playlist.channels, playlist_path.name)
        print(f"Built generated EPG ({unique_count} channels, {GENERATED_HOURS} hours).")

    output_path = output_m3u_path(playlist_path)
    output_path.write_text(embed_xmltv_in_m3u(text, xml_bytes), encoding="utf-8")
    print(f"Wrote M3U with the XMLTV guide at the top: {output_path.name}")
    return output_path


def main(argv: list[str]) -> int:
    folder, files = find_playlists()
    if len(argv) > 1:
        requested = Path(argv[1]).expanduser()
        if not requested.is_absolute():
            for base in (Path.cwd(), SCRIPT_DIR, folder):
                candidate = (base / requested).resolve()
                if candidate.is_file():
                    requested = candidate
                    break
        if not requested.is_file():
            raise SystemExit(f"Playlist not found: {argv[1]}")
        chosen = requested.resolve()
    else:
        chosen = choose_playlist(folder, files)

    build_epg(chosen)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv))
    except KeyboardInterrupt:
        print("\nCancelled.")
        raise SystemExit(130)
