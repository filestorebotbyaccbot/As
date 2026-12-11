import os
import re
import json
import html
import tempfile
from urllib.parse import urlparse
import aiohttp
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
    "Referer": "https://pocketfm.com/",
}

MEDIA_URL_RE = re.compile(
    r"https?://[^\s"'<>\\]+\.(?:mp3|m4a|aac|ogg|wav|m3u8)(?:\?[^\s"'<>\\]*)?",
    re.I,
)


def extract_show_id(url: str) -> str:
    parsed = urlparse(url.strip())
    parts = [p for p in parsed.path.split("/") if p]
    if parts:
        return parts[-1]
    return re.sub(r"[^a-zA-Z0-9_-]", "", url)[-32:] or "unknown"


def _walk_json_for_episodes(obj, found_episodes: list, meta: dict):
    if isinstance(obj, dict):
        if not meta.get("title") and isinstance(obj.get("title"), str) and (obj.get("story_id") or obj.get("show_id")):
            meta["title"] = obj.get("title")
        if not meta.get("image") and isinstance(obj.get("image_url") or obj.get("cover_image"), str):
            meta["image"] = obj.get("image_url") or obj.get("cover_image")
        for key in ("total_episodes", "totalEpisodes", "episode_count", "episodeCount"):
            if isinstance(obj.get(key), int) and obj[key] > meta.get("total_episodes", 0):
                meta["total_episodes"] = obj[key]

        ep_num = obj.get("episode_number") or obj.get("episodeNumber") or obj.get("index") or obj.get("seq_no")
        ep_title = obj.get("title") or obj.get("episode_title") or obj.get("name")
        media_url = (
            obj.get("media_url")
            or obj.get("audio_url")
            or obj.get("stream_url")
            or obj.get("url")
            or obj.get("hls_url")
        )
        is_free = obj.get("is_free")
        if is_free is None and "is_locked" in obj:
            is_free = not bool(obj.get("is_locked"))

        if isinstance(ep_num, int) and ep_num > 0 and (ep_title or media_url or "is_free" in obj or "is_locked" in obj):
            found_episodes.append(
                {
                    "ep_num": ep_num,
                    "title": str(ep_title or f"Episode {ep_num}").strip(),
                    "is_free": is_free,
                    "media_url": media_url if isinstance(media_url, str) and media_url.startswith("http") else None,
                    "duration": obj.get("duration") or obj.get("duration_sec"),
                }
            )

        for v in obj.values():
            _walk_json_for_episodes(v, found_episodes, meta)
    elif isinstance(obj, list):
        for item in obj:
            _walk_json_for_episodes(item, found_episodes, meta)


async def fetch_pocketfm_show(url: str) -> dict:
    clean_url = url.strip()
    show_id = extract_show_id(clean_url)

    result = {
        "show_id": show_id,
        "url": clean_url,
        "http_status": None,
        "protection_signal": "Unknown",
        "title": "Pocket FM Show",
        "image": None,
        "description": "",
        "total_episodes": 0,
        "episodes": [],
    }

    async with aiohttp.ClientSession(headers=HEADERS, timeout=aiohttp.ClientTimeout(total=20)) as session:
        try:
            async with session.get(clean_url, allow_redirects=True) as resp:
                result["http_status"] = resp.status
                result["url"] = str(resp.url)
                if resp.status == 403:
                    result["protection_signal"] = "403 Forbidden (WAF / Anti-Bot / Header Check)"
                    return result
                if resp.status == 401:
                    result["protection_signal"] = "401 Unauthorized (Login / Token Required)"
                    return result
                if resp.status == 429:
                    result["protection_signal"] = "429 Too Many Requests (Rate Limited)"
                    return result
                if resp.status != 200:
                    result["protection_signal"] = f"HTTP {resp.status} (Blocked or Unavailable)"
                    return result

                page_html = await resp.text()
        except Exception as e:
            result["protection_signal"] = f"Network/Timeout Error ({type(e).__name__})"
            return result

    soup = BeautifulSoup(page_html, "html.parser")

    og_title = soup.find("meta", property="og:title")
    og_image = soup.find("meta", property="og:image")
    og_desc = soup.find("meta", property="og:description")

    if og_title and og_title.get("content"):
        t = html.unescape(og_title["content"].strip())
        result["title"] = re.sub(r"\s*[-|]\s*Pocket FM.*$", "", t, flags=re.I).strip() or t
    if og_image and og_image.get("content"):
        result["image"] = og_image["content"].strip()
    if og_desc and og_desc.get("content"):
        result["description"] = html.unescape(og_desc["content"].strip())[:350]

    found_episodes = []
    meta = {}
    next_data = soup.find("script", id="__NEXT_DATA__")
    if next_data and next_data.string:
        try:
            parsed_json = json.loads(next_data.string)
            _walk_json_for_episodes(parsed_json, found_episodes, meta)
        except Exception:
            pass

    if meta.get("title"):
        result["title"] = meta["title"]
    if meta.get("image"):
        result["image"] = meta["image"]

    # Detect exact total episodes count first
    total_eps = meta.get("total_episodes", 0)
    if not total_eps:
        ep_counts = re.findall(r'"(?:totalEpisodes|total_episodes|episodeCount|episodesCount)"\s*:\s*(\d+)', page_html)
        if ep_counts:
            total_eps = max(int(x) for x in ep_counts)
        else:
            txt_counts = re.findall(r"(\d+)\s*(?:Episodes?|एपिसोड)(?!\s*\+)", soup.get_text(" "), flags=re.I)
            if txt_counts:
                total_eps = max(int(x) for x in txt_counts)

    dedup = {}
    for ep in found_episodes:
        num = ep["ep_num"]
        if num not in dedup or (ep.get("media_url") and not dedup[num].get("media_url")):
            dedup[num] = ep

    sorted_eps = [dedup[k] for k in sorted(dedup.keys())]
    if not total_eps and sorted_eps:
        total_eps = max(ep["ep_num"] for ep in sorted_eps)

    result["total_episodes"] = total_eps
    result["episodes"] = sorted_eps

    if sorted_eps:
        has_media = any(ep.get("media_url") for ep in sorted_eps)
        if has_media:
            result["protection_signal"] = "200 OK — Public Metadata + Direct Media URLs Found"
        else:
            result["protection_signal"] = "200 OK — Episode Metadata Public, Media URLs Protected/Token-Gated"
    else:
        result["protection_signal"] = "200 OK — Basic Page Metadata Only (Episodes Loaded Dynamically)"

    return result


async def inspect_and_download_episode(show_data: dict, ep_num: int) -> dict:
    """Checks an episode and downloads its audio file if a public direct audio URL is exposed."""
    episodes = show_data.get("episodes", [])
    ep_obj = next((e for e in episodes if e.get("ep_num") == ep_num), None)

    base_url = show_data.get("url", "").rstrip("/")
    candidate_urls = []
    if ep_obj and ep_obj.get("media_url"):
        candidate_urls.append(("Parsed Media URL", ep_obj["media_url"]))
    if base_url:
        candidate_urls.append(("Episode Page", f"{base_url}/episode-{ep_num}"))

    probe_status = "No Public Audio URL Exposed"
    accessible_url = None
    content_type = None
    audio_path = None
    audio_error = None

    async with aiohttp.ClientSession(headers=HEADERS, timeout=aiohttp.ClientTimeout(total=25)) as session:
        for label, target in candidate_urls:
            try:
                async with session.get(target, allow_redirects=True) as resp:
                    ctype = resp.headers.get("Content-Type", "")
                    if resp.status == 200:
                        probe_status = f"200 OK ({label})"
                        accessible_url = str(resp.url)
                        content_type = ctype

                        # Check if direct audio file
                        if "audio/" in ctype.lower() or re.search(r"\.(mp3|m4a|aac|ogg|wav)(?:\?|$)", accessible_url, re.I):
                            ext = ".mp3"
                            m_ext = re.search(r"\.(mp3|m4a|aac|ogg|wav)", accessible_url, re.I)
                            if m_ext:
                                ext = "." + m_ext.group(1).lower()
                            tmp_file = tempfile.NamedTemporaryFile(delete=False, suffix=ext)
                            total_bytes = 0
                            max_bytes = 150 * 1024 * 1024  # 150 MB safety cap
                            async for chunk in resp.content.iter_chunked(65536):
                                total_bytes += len(chunk)
                                if total_bytes > max_bytes:
                                    tmp_file.close()
                                    os.remove(tmp_file.name)
                                    audio_error = "Audio file exceeds 150 MB safety limit"
                                    break
                                tmp_file.write(chunk)
                            else:
                                tmp_file.close()
                                if total_bytes > 1024:
                                    audio_path = tmp_file.name
                                else:
                                    os.remove(tmp_file.name)
                                    audio_error = "Empty or non-audio response body"
                            break

                        # If HTML page returned, check if a direct public audio file URL is embedded
                        if "text/html" in ctype.lower():
                            html_body = await resp.text()
                            media_hits = MEDIA_URL_RE.findall(html_body)
                            direct_audio = next(
                                (u for u in media_hits if not u.lower().endswith(".m3u8") and ".m3u8?" not in u.lower()),
                                None,
                            )
                            if direct_audio:
                                async with session.get(direct_audio, allow_redirects=True) as aresp:
                                    actype = aresp.headers.get("Content-Type", "")
                                    if aresp.status == 200 and ("audio/" in actype.lower() or re.search(r"\.(mp3|m4a|aac|ogg|wav)", str(aresp.url), re.I)):
                                        accessible_url = str(aresp.url)
                                        content_type = actype
                                        m_ext = re.search(r"\.(mp3|m4a|aac|ogg|wav)", accessible_url, re.I)
                                        ext = "." + m_ext.group(1).lower() if m_ext else ".mp3"
                                        tmp_file = tempfile.NamedTemporaryFile(delete=False, suffix=ext)
                                        total_bytes = 0
                                        async for chunk in aresp.content.iter_chunked(65536):
                                            total_bytes += len(chunk)
                                            if total_bytes > 150 * 1024 * 1024:
                                                tmp_file.close()
                                                os.remove(tmp_file.name)
                                                audio_error = "Audio file exceeds 150 MB safety limit"
                                                break
                                            tmp_file.write(chunk)
                                        else:
                                            tmp_file.close()
                                            if total_bytes > 1024:
                                                audio_path = tmp_file.name
                                            else:
                                                os.remove(tmp_file.name)
                                                audio_error = "Audio body too small"
                                        break
                            elif media_hits:
                                probe_status = f"200 OK — HLS/Stream URL Found ({media_hits[0][:70]})"
                                break
                            else:
                                probe_status = "200 OK — Page Loaded, No Public Direct Audio File Exposed"
                                break

                    elif resp.status in (401, 403):
                        probe_status = f"HTTP {resp.status} — Protected / Auth Required ({label})"
                    elif resp.status == 429:
                        probe_status = f"HTTP 429 — Rate Limited ({label})"
                    else:
                        probe_status = f"HTTP {resp.status} ({label})"
            except Exception as e:
                probe_status = f"Request Error: {type(e).__name__}"

    return {
        "ep_num": ep_num,
        "title": ep_obj["title"] if ep_obj else f"Episode {ep_num}",
        "is_free": ep_obj.get("is_free") if ep_obj else None,
        "duration": ep_obj.get("duration") if ep_obj else None,
        "probe_status": probe_status,
        "accessible_url": accessible_url,
        "content_type": content_type,
        "audio_path": audio_path,
        "audio_error": audio_error,
    }
