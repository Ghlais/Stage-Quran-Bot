"""Stage Quran Bot v2 - Quran radio for Discord voice/stage channels + web dashboard."""
import asyncio
import hmac
import json
import logging
import os
import random
import re
import secrets
import shutil
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import aiohttp
import discord
try:
    import yt_dlp
except ImportError:  # not needed while YouTube is disabled
    yt_dlp = None
from aiohttp import web
from dotenv import load_dotenv

BASE = Path(__file__).parent
load_dotenv(BASE / ".env")
log = logging.getLogger("quranbot")


def env_int(name, default=0):
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GUILD_ID = env_int("GUILD_ID")
DEFAULT_CHANNEL_ID = env_int("CHANNEL_ID")
PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
# On hosting panels (Pterodactyl) the allocated port is in SERVER_PORT and we must listen on 0.0.0.0
ON_PANEL = bool(os.getenv("SERVER_PORT"))
HOST = (os.getenv("DASHBOARD_HOST") or "").strip() or ("0.0.0.0" if ON_PANEL else "127.0.0.1")
PORT = env_int("DASHBOARD_PORT") or env_int("SERVER_PORT", 8080)

FFMPEG = shutil.which("ffmpeg")
if not FFMPEG:
    try:
        import imageio_ffmpeg
        FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        FFMPEG = None

COOKIES = Path(os.getenv("YOUTUBE_COOKIES") or BASE / "cookies.txt")
if not COOKIES.is_file():
    COOKIES = None

PLAYLIST_FILE = BASE / "playlist.json"
STATE_FILE = BASE / "state.json"
CACHE_TTL = 6 * 3600
YOUTUBE_ENABLED = False  # YouTube source is "coming soon"
SLASH2 = "/" * 2
HTTPS = "https:" + SLASH2
API = HTTPS + "mp3quran.net/api/v3"
YT = HTTPS + "www.youtube.com"
DEFAULT_RADIO_ID = 108  # radio: mixed reciters


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path, data):
    try:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as e:
        log.warning("Could not save %s: %s", path.name, e)


def normalize_youtube(raw):
    """Accepts a playlist / channel / video link (or bare playlist id). Returns (url, error)."""
    raw = (raw or "").strip()
    if not raw:
        return None, "الصق رابط يوتيوب"
    if re.fullmatch(r"(PL|UU|OLAK|FL|LL|RD)[A-Za-z0-9_-]{10,60}", raw):
        return f"{YT}/playlist?list={raw}", None
    if (":" + SLASH2) not in raw:
        raw = HTTPS + ("www.youtube.com/" + raw if raw.startswith("@") else raw)
    u = urlparse(raw)
    host = (u.hostname or "").lower()
    if not (host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")):
        return None, "ده مش رابط يوتيوب"
    qs = parse_qs(u.query)
    lst = qs.get("list", [""])[0]
    if lst:
        if re.fullmatch(r"[A-Za-z0-9_-]{10,60}", lst):
            return f"{YT}/playlist?list={lst}", None
        return None, "رابط الـ Playlist مش مظبوط"
    parts = [x for x in u.path.split("/") if x]
    if parts and parts[0].startswith("@"):
        return f"{YT}/{parts[0]}/videos", None
    if len(parts) >= 2 and parts[0] in ("channel", "c", "user"):
        return f"{YT}/{parts[0]}/{parts[1]}/videos", None
    vid = ""
    if host == "youtu.be" and parts:
        vid = parts[0]
    elif parts[:1] == ["watch"]:
        vid = qs.get("v", [""])[0]
    elif parts[:1] in (["shorts"], ["live"], ["embed"]) and len(parts) > 1:
        vid = parts[1]
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        return f"{YT}/watch?v={vid}", None
    return None, "مقدرتش أفهم الرابط ده. الصق رابط Playlist أو قناة أو فيديو من يوتيوب."


def yt_target(r):
    return r.get("url") or f"{YT}/playlist?list={r['playList']}"


def clean_error(e):
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).strip()
    low = msg.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        return ("يوتيوب رافض الطلب من الاستضافة دي (بيطلب تأكيد إنك مش بوت). "
                "استخدم تبويب إذاعات أو قرّاء، أو حط ملف cookies.txt جنب main.py.")
    if "private" in low or "unavailable" in low:
        return "الفيديو أو القائمة دي مش متاحة (خاصة أو اتحذفت)."
    return "خطأ: " + msg[:160]


# ---------- yt-dlp helpers (blocking, run in threads) ----------
def ydl_opts(**extra):
    o = {"quiet": True, "no_warnings": True, "no_color": True, "skip_download": True, "socket_timeout": 20}
    if COOKIES:
        o["cookiefile"] = str(COOKIES)
    if os.getenv("YOUTUBE_PROXY"):
        o["proxy"] = os.getenv("YOUTUBE_PROXY").strip()
    o.update(extra)
    return o


def extract_playlist(url):
    with yt_dlp.YoutubeDL(ydl_opts(extract_flat="in_playlist", playlistend=1000)) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        return []
    entries = info.get("entries")
    if entries is None:  # a single video
        return [{"id": info["id"], "title": info.get("title") or info["id"]}] if info.get("id") else []
    out = []
    for e in entries:
        if not e or not e.get("id"):
            continue
        title = e.get("title") or e["id"]
        if title in ("[Private video]", "[Deleted video]"):
            continue
        out.append({"id": e["id"], "title": title})
    return out


def resolve_stream(video_id):
    with yt_dlp.YoutubeDL(ydl_opts(format="bestaudio/best", noplaylist=True)) as ydl:
        info = ydl.extract_info(f"{YT}/watch?v={video_id}", download=False)
    url = info.get("url") or ((info.get("requested_formats") or [{}])[0]).get("url")
    if not url:
        raise RuntimeError("مقدرتش أجيب رابط الصوت للفيديو ده.")
    return url, (info.get("http_headers") or {}).get("User-Agent")


async def fetch_json(url):
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "stage-quran-bot"}) as sess:
        async with sess.get(url) as r:
            r.raise_for_status()
            return await r.json(content_type=None)


# ---------- Player ----------
class Player:
    def __init__(self, client):
        self.client = client
        self.reciters = [r for r in read_json(PLAYLIST_FILE, {}).get("reciters", [])
                         if isinstance(r, dict) and r.get("name") and (r.get("playList") or r.get("url"))]
        st = read_json(STATE_FILE, {})
        self.enabled = st.get("enabled", True)
        self.volume = min(1.0, max(0.0, st.get("volume", 0.7)))
        self.shuffle = st.get("shuffle", False)
        self.cycle = st.get("cycle", True)
        self.reciter_idx = st.get("reciter_idx", 0)
        if not 0 <= self.reciter_idx < len(self.reciters):
            self.reciter_idx = 0
        self.channel_id = st.get("channel_id") or DEFAULT_CHANNEL_ID
        self.source = st.get("source", "radio")  # radio | quran | youtube
        if not YOUTUBE_ENABLED and self.source == "youtube":
            self.source = "radio"
        self.radio_id = st.get("radio_id", DEFAULT_RADIO_ID)
        self.quran_reciter = st.get("quran_reciter", 0)
        self.quran_moshaf = st.get("quran_moshaf", 0)
        self.queue_label = ""
        self.catalog = None
        self.queue = None
        self.queue_version = 0
        self.pos = 0
        self.gen = 0
        self.current = None
        self.audio = None
        self.last_error = ""
        self.notice = ""
        self.cache = {}

    # --- basics ---
    @property
    def guild(self):
        return self.client.get_guild(GUILD_ID)

    @property
    def vc(self):
        g = self.guild
        return g.voice_client if g else None

    def save_state(self):
        write_json(STATE_FILE, {
            "enabled": self.enabled, "volume": self.volume, "shuffle": self.shuffle,
            "cycle": self.cycle, "reciter_idx": self.reciter_idx, "channel_id": self.channel_id,
            "source": self.source, "radio_id": self.radio_id,
            "quran_reciter": self.quran_reciter, "quran_moshaf": self.quran_moshaf})

    def save_reciters(self):
        write_json(PLAYLIST_FILE, {"reciters": self.reciters})

    # --- voice connection ---
    async def ensure_connected(self):
        guild = self.guild
        if not guild:
            self.last_error = "السيرفر مش موجود. اتأكد من GUILD_ID وإن البوت داخل السيرفر."
            return None
        channel = guild.get_channel(self.channel_id)
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            self.last_error = "الروم مش موجود أو مش صوتي. اختار روم من لوحة التحكم."
            return None
        if not channel.permissions_for(guild.me).connect:
            self.last_error = "البوت معندوش صلاحية Connect في الروم ده."
            return None
        vc = guild.voice_client
        try:
            if vc and not vc.is_connected():
                await vc.disconnect(force=True)
                vc = None
            if vc and vc.channel.id != channel.id:
                await vc.move_to(channel)
            elif not vc:
                vc = await channel.connect(reconnect=True, timeout=30)
        except (asyncio.TimeoutError, discord.ClientException, discord.ConnectionClosed,
                aiohttp.ClientError, OSError) as e:
            log.warning("Voice connect failed (%s): %s. Will retry.", type(e).__name__, e)
            self.last_error = "مقدرتش أدخل الروم الصوتي (الاتصال بديسكورد اتقطع لحظة). هحاول تاني."
            try:
                stale = guild.voice_client
                if stale:
                    await stale.disconnect(force=True)
            except Exception:
                pass
            return None
        if isinstance(channel, discord.StageChannel):
            await self.become_speaker(channel)
        return vc

    async def become_speaker(self, channel):
        me = channel.guild.me
        try:
            if channel.instance is None:
                await channel.create_instance(topic="تلاوة القرآن الكريم")
        except discord.HTTPException:
            pass
        if me.voice and not me.voice.suppress:
            return
        try:
            await me.edit(suppress=False)
            self.notice = ""
        except discord.HTTPException:
            try:
                await me.request_to_speak()
                self.notice = "البوت طلب الكلام في الـ Stage. اعمله Accept، أو اديله صلاحية Mute Members."
            except discord.HTTPException:
                self.notice = "البوت مش قادر يتكلم في الـ Stage. اديله صلاحية Mute Members."

    # --- playlists ---
    async def fetch_playlist(self, pid):
        hit = self.cache.get(pid)
        if hit and time.time() - hit[0] < CACHE_TTL:
            return list(hit[1])
        entries = await asyncio.to_thread(extract_playlist, pid)
        if entries:
            self.cache[pid] = (time.time(), entries)
        return list(entries)

    async def ensure_catalog(self):
        if self.catalog and time.time() - self.catalog["time"] < CACHE_TTL:
            return self.catalog
        try:
            rad, rec, sur = await asyncio.gather(
                fetch_json(f"{API}/radios?language=ar"),
                fetch_json(f"{API}/reciters?language=ar"),
                fetch_json(f"{API}/suwar?language=ar"))
            radios = [{"id": int(r["id"]), "name": (r.get("name") or "").strip(), "url": r["url"]}
                      for r in rad.get("radios", []) if r.get("url")]
            sw = sur.get("suwar", sur) if isinstance(sur, dict) else sur
            suwar = {int(x["id"]): (x.get("name") or "").strip() for x in sw}
            reciters = []
            for r in rec.get("reciters", []):
                moshafs = []
                for m in r.get("moshaf", []):
                    nums = [int(n) for n in str(m.get("surah_list", "")).split(",") if n.strip().isdigit()]
                    if m.get("server") and nums:
                        server = m["server"] if m["server"].endswith("/") else m["server"] + "/"
                        moshafs.append({"id": int(m["id"]), "name": (m.get("name") or "").strip(),
                                        "server": server, "surahs": nums})
                if moshafs:
                    reciters.append({"id": int(r["id"]), "name": (r.get("name") or "").strip(), "moshaf": moshafs})
            if not radios and not reciters:
                raise ValueError("empty catalog")
        except Exception as e:
            log.warning("MP3Quran fetch failed: %s", e)
            if self.catalog:
                self.catalog["time"] = time.time() - CACHE_TTL + 300  # retry in 5 minutes
                return self.catalog
            raise ValueError("مقدرتش أجيب البيانات من MP3Quran. اتأكد من النت وجرب تاني.") from e
        self.catalog = {
            "time": time.time(), "radios": radios, "reciters": reciters, "suwar": suwar,
            "public": {
                "radios": [{"id": r["id"], "name": r["name"]} for r in radios],
                "reciters": [{"id": r["id"], "name": r["name"],
                              "moshaf": [{"id": m["id"], "name": m["name"], "count": len(m["surahs"])}
                                         for m in r["moshaf"]]} for r in reciters]}}
        return self.catalog

    async def fallback_to_quran(self, reason):
        """Radio/YouTube not working: switch to a full recitation from MP3Quran's file server."""
        cat = await self.ensure_catalog()
        pick = None
        for rec in cat["reciters"]:
            for mo in rec["moshaf"]:
                if len(mo["surahs"]) == 114 and "حفص" in mo["name"]:
                    pick = (rec, mo)
                    break
            if pick:
                break
        if not pick:
            return
        self.source, self.quran_reciter, self.quran_moshaf = "quran", pick[0]["id"], pick[1]["id"]
        self.queue, self.pos, self.notice = None, 0, reason
        self.save_state()
        log.warning("Switched to reciter %s: %s", pick[0]["name"], reason)

    async def load_queue(self):
        gen = self.gen
        if self.source == "youtube" and not (YOUTUBE_ENABLED and self.reciters):
            self.source = "radio"
        q, label = [], ""
        if self.source == "youtube":
            r = self.reciters[self.reciter_idx]
            q, label = await self.fetch_playlist(yt_target(r)), r["name"]
        else:
            cat = await self.ensure_catalog()
            if self.source == "quran":
                rec = next((x for x in cat["reciters"] if x["id"] == self.quran_reciter), None)
                if rec:
                    mo = next((m for m in rec["moshaf"] if m["id"] == self.quran_moshaf), rec["moshaf"][0])
                    q = [{"title": "سورة " + cat["suwar"].get(n, str(n)), "url": f"{mo['server']}{n:03d}.mp3"}
                         for n in mo["surahs"]]
                    label = rec["name"] + (f" ({mo['name']})" if len(rec["moshaf"]) > 1 else "")
                else:
                    self.notice = "القارئ مش موجود في MP3Quran. رجعت للإذاعة."
                    self.source = "radio"
            if self.source == "radio":
                r = next((x for x in cat["radios"] if x["id"] == self.radio_id), None) or \
                    (cat["radios"][0] if cat["radios"] else None)
                if r:
                    q, label = [{"title": "بث مباشر", "url": r["url"]}], r["name"]
        if gen != self.gen:
            return  # the user switched source while this was loading
        if self.shuffle and self.source != "radio":
            random.shuffle(q)
        self.queue, self.pos, self.queue_label = q, 0, label
        self.queue_version += 1

    def advance_reciter(self):
        if self.cycle and self.reciters:
            self.reciter_idx = (self.reciter_idx + 1) % len(self.reciters)
            self.save_state()
        self.queue = None

    # --- main loop ---
    async def run(self):
        await self.client.wait_until_ready()
        fails = 0
        while True:
            try:
                if not self.enabled:
                    vc = self.vc
                    if vc:
                        await vc.disconnect(force=True)
                    await asyncio.sleep(1)
                    continue
                if not self.client.is_ready():  # gateway is reconnecting; wait instead of failing
                    await asyncio.sleep(2)
                    continue
                vc = await self.ensure_connected()
                if not vc:
                    await asyncio.sleep(10)
                    continue
                if self.queue is None:
                    await self.load_queue()
                    if self.queue is None:
                        continue
                if not self.queue:
                    self.last_error = "القائمة فاضية أو مش متاحة دلوقتي."
                    self.queue = None
                    if self.source == "youtube" and self.cycle:
                        self.advance_reciter()
                    await asyncio.sleep(10)
                    continue
                if self.pos >= len(self.queue):
                    if self.source == "youtube":
                        self.advance_reciter()
                    else:
                        self.queue = None  # reload (and reshuffle) the same source
                    continue
                gen = self.gen
                track = self.queue[self.pos]
                self.pos += 1
                self.current = {**track, "reciter": self.queue_label}
                if track.get("url"):
                    url, ua = track["url"], None
                else:
                    url, ua = await asyncio.to_thread(resolve_stream, track["id"])
                if gen != self.gen or not self.enabled:
                    continue
                before = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
                ua = ua or ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
                before += f' -user_agent "{ua}"'
                src = discord.PCMVolumeTransformer(
                    discord.FFmpegPCMAudio(url, executable=FFMPEG or "ffmpeg", before_options=before, options="-vn"),
                    volume=self.volume)
                self.audio = src
                done = asyncio.Event()
                loop = asyncio.get_running_loop()

                def after(err, done=done, loop=loop):
                    if err:
                        log.warning("Playback error: %s", err)
                    loop.call_soon_threadsafe(done.set)

                if vc.is_playing() or vc.is_paused():
                    vc.stop()
                vc.play(src, after=after)
                self.last_error = ""
                started = time.monotonic()
                await done.wait()
                self.audio = None
                if gen == self.gen and time.monotonic() - started < 3:
                    if self.source == "radio":
                        raise RuntimeError("الإذاعة دي مش بترد دلوقتي. جرّب إذاعة تانية أو تبويب قرّاء.")
                    raise RuntimeError("المقطع وقف بعد ثواني. هحاول تاني.")
                fails = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                fails += 1
                if isinstance(e, RuntimeError):
                    log.warning("Playback problem (source=%s, try %s): %s", self.source, fails, e)
                    self.last_error = str(e)[:160]
                else:
                    self.last_error = clean_error(e)
                    if type(e).__name__ == "DownloadError":
                        log.warning("YouTube error: %s", self.last_error)
                    else:
                        log.exception("Loop error")
                if self.source in ("radio", "youtube") and fails >= 3:
                    reason = ("الإذاعات مش شغالة عند MP3Quran دلوقتي، فشغّلت قارئ بدالها. ارجع للإذاعة من اللوحة لما ترجع."
                              if self.source == "radio" else
                              "يوتيوب مش شغال من الاستضافة دي، فشغّلت قارئ من MP3Quran بداله.")
                    try:
                        await self.fallback_to_quran(reason)
                        if self.source == "quran":
                            fails = 0
                            self.last_error = ""
                    except Exception:
                        log.exception("Fallback failed")
                await asyncio.sleep(min(30, 3 * fails))

    # --- controls ---
    def interrupt(self):
        self.gen += 1
        vc = self.vc
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()

    def pause(self):
        vc = self.vc
        if vc and vc.is_playing():
            vc.pause()

    def resume(self):
        vc = self.vc
        if vc and vc.is_paused():
            vc.resume()

    def start(self):
        self.enabled = True
        self.save_state()

    def stop(self):
        self.enabled = False
        self.save_state()
        self.interrupt()

    def skip(self):
        self.interrupt()

    def prev(self):
        self.pos = max(0, self.pos - 2)
        self.interrupt()

    def jump(self, i):
        if self.queue and 0 <= i < len(self.queue):
            self.pos = i
            self.enabled = True
            self.interrupt()

    def set_reciter(self, i):
        if not YOUTUBE_ENABLED:
            raise ValueError("يوتيوب قريبًا")
        if not 0 <= i < len(self.reciters):
            raise ValueError("قارئ غير موجود")
        self.source, self.reciter_idx = "youtube", i
        self.switch()

    def switch(self):
        self.queue, self.pos, self.enabled, self.notice = None, 0, True, ""
        self.save_state()
        self.interrupt()

    async def set_radio(self, rid):
        cat = await self.ensure_catalog()
        if not any(r["id"] == rid for r in cat["radios"]):
            raise ValueError("الإذاعة دي مش موجودة")
        self.source, self.radio_id = "radio", rid
        self.switch()

    async def set_quran(self, rid, mid):
        cat = await self.ensure_catalog()
        rec = next((r for r in cat["reciters"] if r["id"] == rid), None)
        if not rec or not any(m["id"] == mid for m in rec["moshaf"]):
            raise ValueError("القارئ ده مش موجود")
        self.source, self.quran_reciter, self.quran_moshaf = "quran", rid, mid
        self.switch()

    def set_volume(self, percent):
        self.volume = min(1.0, max(0.0, percent / 100))
        if self.audio:
            self.audio.volume = self.volume
        self.save_state()

    def toggle(self, key):
        if key not in ("shuffle", "cycle"):
            raise ValueError("إعداد غير معروف")
        setattr(self, key, not getattr(self, key))
        self.save_state()

    def set_channel(self, cid):
        g = self.guild
        ch = g.get_channel(cid) if g else None
        if not isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
            raise ValueError("الروم ده مش صوتي")
        self.channel_id = cid
        self.save_state()
        self.interrupt()

    async def reconnect(self):
        self.interrupt()
        vc = self.vc
        if vc:
            await vc.disconnect(force=True)

    def add_reciter(self, name, raw):
        if not YOUTUBE_ENABLED:
            raise ValueError("يوتيوب قريبًا")
        name = (name or "").strip()[:60]
        if not name:
            raise ValueError("اكتب اسم القارئ")
        url, err = normalize_youtube(raw)
        if err:
            raise ValueError(err)
        self.reciters.append({"name": name, "url": url})
        self.save_reciters()

    def remove_reciter(self, i):
        if not YOUTUBE_ENABLED:
            raise ValueError("يوتيوب قريبًا")
        if not 0 <= i < len(self.reciters) or len(self.reciters) == 1:
            raise ValueError("مينفعش تمسح آخر قارئ")
        del self.reciters[i]
        self.save_reciters()
        if i == self.reciter_idx:
            self.reciter_idx = min(i, len(self.reciters) - 1)
            if self.source == "youtube":
                self.queue, self.pos = None, 0
                self.interrupt()
        elif i < self.reciter_idx:
            self.reciter_idx -= 1
        self.save_state()

    # --- state for dashboard ---
    def snapshot(self, with_queue):
        vc, g = self.vc, self.guild
        ch = g.get_channel(self.channel_id) if g else None
        if not self.enabled:
            status = "stopped"
        elif vc and vc.is_paused():
            status = "paused"
        elif vc and vc.is_playing():
            status = "playing"
        elif vc and vc.is_connected():
            status = "loading"
        else:
            status = "connecting"
        d = {
            "status": status, "volume": round(self.volume * 100),
            "shuffle": self.shuffle, "cycle": self.cycle,
            "source": self.source, "radio_id": self.radio_id,
            "quran_reciter": self.quran_reciter, "quran_moshaf": self.quran_moshaf,
            "reciter_idx": self.reciter_idx,
            "reciters": [{"name": r["name"], "playlist": r.get("url") or r.get("playList")} for r in self.reciters],
            "current": self.current if status != "stopped" else None,
            "pos": self.pos, "queue_version": self.queue_version,
            "channel_id": str(self.channel_id), "channel_name": ch.name if ch else None,
            "channels": [{"id": str(c.id), "name": c.name, "stage": isinstance(c, discord.StageChannel)}
                         for c in (list(g.voice_channels) + list(g.stage_channels))] if g else [],
            "error": self.last_error, "notice": self.notice,
            "bot": self.client.user.name if self.client.user else "",
        }
        if with_queue:
            d["queue"] = [t["title"] for t in (self.queue or [])]
        return d


# ---------- Web dashboard ----------
SESSIONS = set()
FAILS = {}


@web.middleware
async def security_mw(request, handler):
    if request.path.startswith("/api/") and request.path != "/api/login":
        if request.cookies.get("sid") not in SESSIONS:
            return web.json_response({"error": "غير مسجّل دخول"}, status=401)
    resp = await handler(request)
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline' "
        + HTTPS + "fonts.googleapis.com; font-src " + HTTPS + "fonts.gstatic.com; "
        "script-src 'self' 'unsafe-inline'")
    return resp


async def page(request):
    return web.FileResponse(BASE / "dashboard.html")


async def api_login(request):
    ip = request.remote or "?"
    now = time.time()
    FAILS[ip] = [t for t in FAILS.get(ip, []) if now - t < 300]
    if len(FAILS[ip]) >= 5:
        return web.json_response({"error": "محاولات كتير. استنى 5 دقايق."}, status=429)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    given = str(body.get("password", "")).encode()
    if not hmac.compare_digest(given, PASSWORD.encode()):
        FAILS[ip].append(now)
        await asyncio.sleep(1)
        return web.json_response({"error": "كلمة السر غلط"}, status=401)
    sid = secrets.token_urlsafe(32)
    SESSIONS.add(sid)
    resp = web.json_response({"ok": True})
    resp.set_cookie("sid", sid, httponly=True, samesite="Strict", max_age=7 * 86400)
    return resp


async def api_logout(request):
    SESSIONS.discard(request.cookies.get("sid"))
    resp = web.json_response({"ok": True})
    resp.del_cookie("sid")
    return resp


async def api_state(request):
    p = request.app["player"]
    with_queue = request.query.get("qv") != str(p.queue_version)
    return web.json_response(p.snapshot(with_queue))


async def api_catalog(request):
    try:
        cat = await request.app["player"].ensure_catalog()
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=502)
    return web.json_response(cat["public"])


async def api_action(request):
    p = request.app["player"]
    action = request.match_info["action"]
    try:
        data = await request.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    try:
        if action in ("pause", "resume", "start", "stop", "skip", "prev"):
            getattr(p, action)()
        elif action == "volume":
            p.set_volume(float(data["value"]))
        elif action == "reciter":
            p.set_reciter(int(data["index"]))
        elif action == "radio":
            await p.set_radio(int(data["id"]))
        elif action == "quran":
            await p.set_quran(int(data["reciter"]), int(data["moshaf"]))
        elif action == "jump":
            p.jump(int(data["index"]))
        elif action == "toggle":
            p.toggle(str(data["key"]))
        elif action == "channel":
            p.set_channel(int(data["id"]))
        elif action == "reconnect":
            await p.reconnect()
        elif action == "add_reciter":
            p.add_reciter(data.get("name"), data.get("link"))
        elif action == "remove_reciter":
            p.remove_reciter(int(data["index"]))
        else:
            return web.json_response({"error": "أمر غير معروف"}, status=404)
    except (ValueError, KeyError, TypeError) as e:
        return web.json_response({"error": str(e) or "بيانات غير صحيحة"}, status=400)
    except Exception:
        log.exception("Action failed: %s", action)
        return web.json_response({"error": "حصل خطأ غير متوقع. شوف الـ console."}, status=500)
    return web.json_response(p.snapshot(False))


async def start_web(player):
    app = web.Application(middlewares=[security_mw])
    app["player"] = player
    app.add_routes([
        web.get("/", page),
        web.post("/api/login", api_login),
        web.post("/api/logout", api_logout),
        web.get("/api/state", api_state),
        web.get("/api/catalog", api_catalog),
        web.post("/api/{action}", api_action),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, HOST, PORT).start()
    except OSError as e:  # e.g. a domain name was put in DASHBOARD_HOST
        log.warning("Cannot listen on %s:%s (%s). Using 0.0.0.0 instead.", HOST, PORT, e)
        await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("Dashboard running at %s%s:%s", "http:" + SLASH2, HOST, PORT)


# ---------- Bot ----------
BANNER = """
    ██╗    ██╗██╗ ██████╗██╗  ██╗    ███████╗████████╗██╗   ██╗██████╗ ██╗ ██████╗
    ██║    ██║██║██╔════╝██║ ██╔╝    ██╔════╝╚══██╔══╝██║   ██║██╔══██╗██║██╔═══██╗
    ██║ █╗ ██║██║██║     █████╔╝     ███████╗   ██║   ██║   ██║██║  ██║██║██║   ██║
    ██║███╗██║██║██║     ██╔═██╗     ╚════██║   ██║   ██║   ██║██║  ██║██║██║   ██║
    ╚███╔███╔╝██║╚██████╗██║  ██╗    ███████║   ██║   ╚██████╔╝██████╔╝██║╚██████╔╝
     ╚══╝╚══╝ ╚═╝ ╚═════╝╚═╝  ╚═╝    ╚══════╝   ╚═╝    ╚═════╝ ╚═════╝ ╚═╝ ╚═════╝
"""
GREEN, BLUE, YELLOW, RESET = "\x1b[32m", "\x1b[34m", "\x1b[33m", "\x1b[0m"


def print_banner():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    print(BANNER)


def print_credits(name):
    print(f"{GREEN}Bot is online! {name}{RESET}")
    print(f"{BLUE}Code by Wick Studio{RESET}")
    print(f"{YELLOW}discord.gg/wicks{RESET}")


def install_anticrash():
    def hook(exc_type, exc, tb):
        print(" [antiCrash] :: Uncaught Exception/Catch")
        sys.__excepthook__(exc_type, exc, tb)
    sys.excepthook = hook


def loop_exception_handler(loop, context):
    print(" [antiCrash] :: Unhandled Rejection/Catch")
    print(context.get("exception") or context.get("message"))


class QuranBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        super().__init__(intents=intents)
        self.player = Player(self)
        self.tasks = []

    async def setup_hook(self):
        asyncio.get_running_loop().set_exception_handler(loop_exception_handler)
        self.tasks.append(asyncio.create_task(self.player.run()))
        await start_web(self.player)

    async def on_ready(self):
        log.info("Logged in as %s", self.user)
        print_credits(self.user.name)


def main():
    print_banner()
    install_anticrash()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    missing = [k for k, v in {"DISCORD_TOKEN": TOKEN, "GUILD_ID": GUILD_ID,
                              "CHANNEL_ID": DEFAULT_CHANNEL_ID, "DASHBOARD_PASSWORD": PASSWORD}.items() if not v]
    if missing:
        sys.exit("Missing settings in .env file: " + ", ".join(missing))
    log.info("YouTube cookies: %s | proxy: %s", COOKIES or "not found (cookies.txt)",
             "yes" if os.getenv("YOUTUBE_PROXY") else "no")
    if not FFMPEG:
        log.warning("FFmpeg not found - there will be NO audio. Install ffmpeg or run: pip install imageio-ffmpeg")
    QuranBot().run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
