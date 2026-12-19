"""Web İndirici — YouTube, TikTok, X (Twitter) ve Instagram videolarını MP3/MP4 olarak (tamamını veya bir kısmını) indiren yerel web uygulaması.

Sadece bu bilgisayarda çalışır. ayarlar.json'da alan adı (ör. indir.siten.com) tanımlıysa o adresten açılır.
Kişisel kullanım içindir.
"""
import json
import os
import re
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

BASE = Path(__file__).resolve().parent
DOWNLOADS = BASE / "indirilenler"
DOWNLOADS.mkdir(exist_ok=True)
FALLBACK_PORT = 8765


def load_settings():
    path = BASE / "ayarlar.json"
    if not path.exists():
        path.write_text(json.dumps({"alan_adi": "", "instagram_cerez_dosyasi": "", "instagram_cerez_tarayici": ""}, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        data = {}
    domain = str(data.get("alan_adi") or "").strip().lower()
    domain = re.sub(r"^https?://", "", domain).strip("/")
    return domain, data


DOMAIN, SETTINGS = load_settings()
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]"} | ({DOMAIN} if DOMAIN else set())

# deno (YouTube'un JS doğrulaması için) sanal ortamın bin/Scripts klasöründe; PATH'e ekle.
_bin = Path(sys.executable).parent
os.environ["PATH"] = str(_bin) + os.pathsep + os.environ.get("PATH", "")

import yt_dlp  # noqa: E402
from yt_dlp.cookies import CHROMIUM_BASED_BROWSERS as CHROMIUM_BROWSERS  # noqa: E402
from yt_dlp.cookies import SUPPORTED_BROWSERS, CookieLoadError, YoutubeDLCookieJar  # noqa: E402
from yt_dlp.utils import download_range_func  # noqa: E402


def parse_cookie_browser(value):
    """ayarlar.json'daki instagram_cerez_tarayici: "chrome", "firefox", "safari" … ya da "chrome:Profil 1".

    (yt-dlp'nin cookiesfrombrowser değeri, hata mesajı) döndürür. Boşsa ikisi de None: çerez kullanılmaz.
    """
    text = str(value or "").strip()
    if not text:
        return None, None
    name, _, profile = text.partition(":")
    name = name.strip().lower()
    if name not in SUPPORTED_BROWSERS:
        return None, (f"ayarlar.json'daki instagram_cerez_tarayici değeri tanınmadı: \"{text}\". "
                      f"Şunlardan biri olmalı: {', '.join(sorted(SUPPORTED_BROWSERS))}.")
    return (name, profile.strip() or None, None, None), None


def cookie_file_path(value):
    """ayarlar.json'daki instagram_cerez_dosyasi: cookies.txt biçiminde bir dosya. Göreli yol uygulama klasörüne göre."""
    text = str(value or "").strip()
    if not text:
        return None
    path = Path(os.path.expanduser(text))
    return path if path.is_absolute() else BASE / path


IG_COOKIES, IG_COOKIES_ERROR = parse_cookie_browser(SETTINGS.get("instagram_cerez_tarayici"))
IG_COOKIE_FILE = cookie_file_path(SETTINGS.get("instagram_cerez_dosyasi"))

def setup_ffmpeg():
    """imageio-ffmpeg'in getirdiği ffmpeg'i 'ffmpeg' adıyla bir klasöre kopyalar (yt-dlp bu adı arar)."""
    try:
        import shutil

        import imageio_ffmpeg

        src = Path(imageio_ffmpeg.get_ffmpeg_exe())
        dest_dir = BASE / ".ffmpeg"
        dest_dir.mkdir(exist_ok=True)
        dest = dest_dir / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if not dest.exists() or dest.stat().st_size != src.stat().st_size:
            shutil.copy2(src, dest)
            dest.chmod(0o755)
        return str(dest_dir)
    except Exception:  # sistemde kurulu ffmpeg varsa onu kullanır
        return None


FFMPEG = setup_ffmpeg()
if FFMPEG:  # kısmi indirme kontrolü ffmpeg'i yalnızca PATH'te arıyor
    os.environ["PATH"] = FFMPEG + os.pathsep + os.environ["PATH"]

JOBS = {}
JOBS_LOCK = threading.Lock()


def parse_time(value):
    """'90', '1:30', '01:02:03', '1:30.5' -> saniye (float). Boşsa None."""
    value = (value or "").strip()
    if not value:
        return None
    parts = value.replace(",", ".").split(":")
    if len(parts) > 3:
        raise ValueError(f"Geçersiz zaman: {value}")
    total = 0.0
    for p in parts:
        if not re.fullmatch(r"\d+(\.\d+)?", p):
            raise ValueError(f"Geçersiz zaman: {value}")
        total = total * 60 + float(p)
    return total


PLATFORMS = {
    "youtube": ("youtube.com", "youtu.be", "youtube-nocookie.com"),
    "tiktok": ("tiktok.com",),
    "x": ("x.com", "twitter.com"),
    "instagram": ("instagram.com", "instagr.am"),
    "vimeo": ("vimeo.com",),
    "soundcloud": ("soundcloud.com", "snd.sc"),
}

# Yalnızca ses olan platformlar: MP4 seçeneği yok.
AUDIO_ONLY_PLATFORMS = {"soundcloud"}
SOUNDCLOUD_PREVIEW_ONLY = ("Bu parçanın yalnızca 30 saniyelik önizlemesi açık; tamamı SoundCloud aboneliği "
                           "(Go/Go+) gerektiriyor, indirilemez.")

# vimeo.com/123, vimeo.com/123/abcdef (liste dışı), vimeo.com/channels/x/123, vimeo.com/groups/x/videos/123
VIMEO_VIDEO = re.compile(r"^/(?:channels/[^/]+/|groups/[^/]+/videos/)?(\d+)(?:/([0-9a-f]+))?/?$")


def platform(url):
    """Bağlantının hangi siteden olduğu: PLATFORMS'taki adlardan biri ya da 'other' (yt-dlp'nin desteklediği başka bir site)."""
    host = (urlsplit(url if "//" in url else "//" + url).hostname or "").lower()
    for name, domains in PLATFORMS.items():
        if any(host == d or host.endswith("." + d) for d in domains):
            return name
    return "other"


def ytdlp_url(url):
    """yt-dlp'ye verilecek bağlantı. Vimeo'nun video sayfaları yt-dlp'de giriş istiyor; aynı videonun
    gömülü oynatıcı adresi (player.vimeo.com) girişsiz çalışıyor. https://github.com/yt-dlp/yt-dlp/issues/17631"""
    if platform(url) != "vimeo":
        return url
    parts = urlsplit(url if "//" in url else "//" + url)
    if (parts.hostname or "").lower() not in ("vimeo.com", "www.vimeo.com"):
        return url
    m = VIMEO_VIDEO.match(parts.path)
    if not m:
        return url
    video_id, unlisted_hash = m.groups()
    unlisted_hash = unlisted_hash or parse_qs(parts.query).get("h", [None])[0]
    return f"https://player.vimeo.com/video/{video_id}" + (f"?h={unlisted_hash}" if unlisted_hash else "")


def parse_item(value):
    """Çoklu gönderide indirilecek öğenin sırası (1, 2, …). Geçersizse None."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if 1 <= n <= 100 else None


def is_tiktok(url):
    return platform(url) == "tiktok"


def base_opts(url):
    # playlist_items: Birden fazla video içeren bir X gönderisi gibi oynatma listesi dönerse yalnızca ilkini al.
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "playlist_items": "1", "windowsfilenames": True}
    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG
    if platform(url) == "instagram":  # çerezler yalnızca Instagram bağlantılarında
        if IG_COOKIE_FILE:  # dosya tanımlıysa tarayıcı ayarına bakılmaz
            if not IG_COOKIE_FILE.is_file():
                raise ValueError(f"Çerez dosyası bulunamadı: {IG_COOKIE_FILE}. README'deki \"Instagram'da giriş "
                                 "gerektiren içerikler\" adımlarına bak.")
            opts["_ig_cookie_file"] = str(IG_COOKIE_FILE)  # open_ydl okur; yt-dlp'ye verilmez
        elif IG_COOKIES_ERROR:
            raise ValueError(IG_COOKIES_ERROR)
        elif IG_COOKIES:
            opts["cookiesfrombrowser"] = IG_COOKIES
    return opts


def load_instagram_cookies(jar, path):
    """Çerez dosyasından yalnızca instagram.com çerezlerini jar'a ekler.

    Dosya yt-dlp'ye "cookiefile" olarak verilmiyor: yt-dlp iş bitince o dosyanın üstüne yazıyor. Burada yalnızca okunur.
    """
    source = YoutubeDLCookieJar(path)
    try:
        source.load()
    except Exception as err:  # noqa: BLE001
        raise ValueError(f"Çerez dosyası okunamadı ({err}). Dosyanın cookies.txt (Netscape) biçiminde "
                         "dışa aktarıldığından emin ol.") from err
    count = 0
    for cookie in source:
        if is_instagram_cookie(cookie):
            jar.set_cookie(cookie)
            count += 1
    if not count:
        raise ValueError("Çerez dosyasında instagram.com çerezi yok. Dışa aktarırken instagram.com sekmesinde "
                         "olduğundan emin ol.")


def is_instagram_cookie(cookie):
    domain = cookie.domain.lstrip(".").lower()
    return domain == "instagram.com" or domain.endswith(".instagram.com")


def open_ydl(opts):
    """YoutubeDL'i açar. Instagram çerezleri dosyadan ya da tarayıcıdan geliyorsa instagram.com dışındakileri atar:
    başka sitelerin oturumları uygulamanın belleğinde bile kalmasın, hiçbir isteğe eklenmesin."""
    cookie_file = opts.pop("_ig_cookie_file", None)
    ydl = yt_dlp.YoutubeDL(opts)
    try:
        if cookie_file:
            load_instagram_cookies(ydl.cookiejar, cookie_file)
        elif opts.get("cookiesfrombrowser"):
            jar = ydl.cookiejar
            for cookie in [c for c in jar if not is_instagram_cookie(c)]:
                jar.clear(cookie.domain, cookie.path, cookie.name)
    except BaseException:
        ydl.close()
        raise
    return ydl


def find_cause(e, kind):
    """Hata zincirinde (yt-dlp hataları sararak yeniden fırlatıyor) belirli türde bir hata arar."""
    seen = set()
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if isinstance(e, kind):
            return e
        exc_info = getattr(e, "exc_info", None)
        inner = exc_info[1] if isinstance(exc_info, tuple) and len(exc_info) > 1 else None
        e = inner or e.__cause__ or e.__context__
    return None


def blocked_by_macos(detail):
    """yt-dlp klasörü tararken erişim hatalarını yutup "bulunamadı" diyor. Klasöre gerçekten erişebiliyor muyuz?

    Yeni macOS sürümleri başka uygulamaların veri klasörlerini (ör. Chrome'unkini) Tam Disk Erişimi olmadan
    "Operation not permitted" ile kapatıyor.
    """
    m = re.search(r"cookies database in [\"']([^\"']+)[\"']", detail)
    if sys.platform != "darwin" or not m:
        return False
    try:
        os.listdir(m.group(1))
    except PermissionError:
        return True
    except OSError:
        return False
    return False


def cookie_error_message(e):
    cause = e.__cause__ or e.__context__ or e
    detail = re.sub(r"\x1b\[[0-9;]*m", "", str(cause)).replace("ERROR: ", "")
    browser = IG_COOKIES[0] if IG_COOKIES else "tarayıcı"
    name = browser.capitalize()
    if blocked_by_macos(detail):
        return (f"macOS, uygulamanın {name} verilerine erişmesini engelliyor. Sistem Ayarları → Gizlilik ve Güvenlik → "
                "Tam Disk Erişimi listesine Web İndirici uygulamasını ekle (Baslat (Mac).command ile açıyorsan "
                "Terminal'i), sonra uygulamayı kapatıp yeniden aç.")
    if browser == "safari":
        hint = "Safari çerezlerini okumak için uygulamaya Tam Disk Erişimi vermen gerekiyor (README'ye bak)."
    elif browser in CHROMIUM_BROWSERS and sys.platform == "darwin":
        hint = "Anahtar Zinciri izin penceresi çıktıysa \"Her Zaman İzin Ver\"e bas."
    elif browser in CHROMIUM_BROWSERS and os.name == "nt":
        hint = "Windows'ta Chrome tabanlı tarayıcıların çerezleri okunamayabiliyor; Firefox'u dene."
    else:
        hint = "Tarayıcıyı kapatıp tekrar dene."
    return f"{name} çerezleri okunamadı ({detail}). {hint}"


def ig_session():
    """Instagram için hangi oturumun kullanıldığı (hata mesajlarında). Çerez ayarı yoksa None."""
    if IG_COOKIE_FILE:
        return "çerez dosyasındaki oturumu", ("Tarayıcıda Instagram'a giriş yapıp çerez dosyasını yeniden dışa aktar "
                                              "ve uygulamayı yeniden aç.")
    if IG_COOKIES:
        return (f"{IG_COOKIES[0].capitalize()} tarayıcısındaki oturumu",
                "Tarayıcıda Instagram'ı açıp yeniden giriş yap ya da ayarı boşaltıp uygulamayı yeniden aç.")
    return None


def clean_error(e, url=""):
    """yt-dlp hatasını kullanıcının anlayacağı bir mesaja çevirir."""
    if cookie_err := find_cause(e, CookieLoadError):
        return cookie_error_message(cookie_err)
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).replace("ERROR: ", "")
    low = msg.lower()
    if ("you need to log in" in low or "login required" in low or "locked behind the login" in low
            or "only available for registered users" in low):
        if platform(url) == "instagram" and "/stories/" in url and ig_session():
            # yt-dlp'nin bilinen hatası: Instagram hikaye isteği HTTP 500 dönüyor, yt-dlp bunu "giriş gerekli" sanıyor.
            # https://github.com/yt-dlp/yt-dlp/issues/17755
            return ("Instagram hikayeleri şu an indirilemiyor: bu, indirmeyi yapan yt-dlp'nin bilinen bir hatası, "
                    "oturumunda bir sorun yok. Düzeltme yayınlanınca uygulama yeniden açıldığında kendiliğinden "
                    "çalışacak. Gönderiler ve Reels'ler bu hatadan etkilenmiyor.")
        if platform(url) == "instagram" and (session := ig_session()):
            return (f"Instagram bu içerik için {session[0]} kabul etmedi. Hesabının bu içeriği görebildiğinden emin "
                    f"ol; oturumun süresi dolduysa: {session[1]}")
        if platform(url) == "instagram":
            return ("Bu içerik giriş gerektiriyor (gizli hesap ya da hikaye). Instagram oturumunu kullanmak için "
                    "ayarlar.json'daki instagram_cerez_dosyasi ayarını doldurup uygulamayı yeniden aç (README'ye bak).")
        return ("Bu içerik giriş gerektiriyor (gizli hesap, hikaye ya da yaş sınırlı içerik). "
                "Yalnızca herkese açık içerikler indirilebiliyor.")
    if platform(url) == "instagram" and (session := ig_session()) and "failed to parse json" in low:
        # Geçersiz/süresi dolmuş bir oturum çereziyle Instagram boş yanıt döndürüyor.
        return f"Instagram, {session[0]} kabul etmedi; oturumun süresi dolmuş olabilir. {session[1]}"
    if "rate-limit" in low or "rate limit" in low or "http error 429" in low:
        return "Site şu an çok fazla istek aldığını söylüyor. Birkaç dakika sonra tekrar dene."
    if "no video formats found" in low or "there is no video in this post" in low:
        return "Bu bağlantıda indirilebilecek bir video yok (yalnızca fotoğraf olabilir)."
    if "unable to obtain file audio codec" in low:
        return "Bu videoda ses yok, MP3 olarak indirilemez."
    if "is not a valid url" in low:
        return "Yapıştırdığın metin bir bağlantı değil. Videonun bağlantısını kopyalayıp yapıştır."
    if platform(url) == "vimeo":
        if "web client only works when logged-in" in low:
            return ("Vimeo bu tür bağlantılar için giriş istiyor. Videonun kendi sayfasının bağlantısını "
                    "(vimeo.com/123456789 gibi) yapıştır; kanal ve koleksiyon sayfaları indirilemiyor.")
        if "embed-only video" in low:
            return ("Bu Vimeo videosu yalnızca gömülü olduğu sitede oynatılabiliyor. Videonun bulunduğu sayfanın "
                    "bağlantısını yapıştırmayı dene.")
        if "tls fingerprint" in low or "http error 403" in low:
            return ("Vimeo bu videonun indirilmesine izin vermedi. Video yalnızca belirli sitelerde oynatılacak "
                    "şekilde ayarlanmış ya da gizli olabilir.")
    if platform(url) == "soundcloud" and "requested format is not available" in low:
        return SOUNDCLOUD_PREVIEW_ONLY
    if "certificate_verify_failed" in low or "certificate verify failed" in low:
        return ("Siteye güvenli bağlantı kurulamadı (sertifika doğrulanamadı). Bu genelde sitenin ya da ağın "
                "geçici bir sorunudur; birkaç dakika sonra tekrar dene.")
    if "drm protected" in low:
        return "Bu video DRM ile korunuyor (kopya koruması), indirilemez."
    if "unsupported url" in low:
        return "Bu site ya da bağlantı türü desteklenmiyor."
    return msg


# Bir bağlantıda birden fazla öğe olabilen platformlar (Instagram çoklu gönderisi/hikayeler, X çoklu video).
# Bunlarda öğelerin hepsi tek istekte geliyor; kullanıcıya liste gösterilip hangisinin indirileceği seçtiriliyor.
MULTI_ITEM_PLATFORMS = {"instagram", "x"}


def is_video_entry(entry):
    """Instagram'ın çoklu gönderisinde fotoğraflar da öğe olarak gelir ama görüntü kaydı (format) içermez."""
    return bool(entry and (entry.get("formats") or entry.get("url")))


def entry_heights(entry):
    return sorted({f.get("height") for f in entry.get("formats") or [] if f.get("height")}, reverse=True)


def entry_thumbnail(entry):
    if entry.get("thumbnail"):
        return entry["thumbnail"]
    thumbs = [t for t in entry.get("thumbnails") or [] if t.get("url")]
    if not thumbs:
        return None
    return max(thumbs, key=lambda t: (t.get("width") or 0) * (t.get("height") or 0))["url"]


def describe_items(entries):
    return [{
        "index": i,
        "video": is_video_entry(e),
        "thumbnail": entry_thumbnail(e or {}),
        "duration": (e or {}).get("duration"),
        "heights": entry_heights(e or {}),
    } for i, e in enumerate(entries, start=1)]


def get_info(url):
    items = item = None
    with open_ydl(base_opts(url)) as ydl:
        if platform(url) in MULTI_ITEM_PLATFORMS:
            raw = ydl.extract_info(ytdlp_url(url), download=False, process=False)
            if raw.get("_type") == "playlist":
                entries = list(raw.get("entries") or [])
                item = next((i for i, e in enumerate(entries, start=1) if is_video_entry(e)), None)
                if item is None:
                    raise ValueError("Bu gönderide video yok, yalnızca fotoğraf var.")
                items = describe_items(entries)
                raw["entries"] = entries
                ydl.params["playlist_items"] = str(item)  # yalnızca seçilen öğe işlensin
            info = ydl.process_ie_result(raw, download=False)
        else:
            info = ydl.extract_info(ytdlp_url(url), download=False)
    if info.get("_type") == "playlist":
        entries = [e for e in info.get("entries") or [] if e]
        if not entries:
            raise ValueError("Bu bağlantıda indirilebilecek bir video bulunamadı.")
        info = entries[0]
    formats = info.get("formats") or []
    if platform(url) == "soundcloud" and formats and all("preview" in (f.get("format_id") or "") for f in formats):
        raise ValueError(SOUNDCLOUD_PREVIEW_ONLY)
    return {
        "title": info.get("title"),
        "channel": info.get("channel") or info.get("uploader"),
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "heights": entry_heights(info),
        "source": platform(url),
        "video_count": len(items) if items else None,
        "item": item,
        "items": items if items and len(items) > 1 else None,
    }


def update_job(job_id, **kw):
    with JOBS_LOCK:
        JOBS[job_id].update(kw)


def run_job(job_id, url, fmt, quality, start, end, item=None):
    def progress_hook(d):
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            pct = (d.get("downloaded_bytes", 0) / total * 100) if total else None
            update_job(job_id, status="downloading", percent=pct, speed=d.get("_speed_str", "").strip(),
                       eta=d.get("_eta_str", "").strip())
        elif d["status"] == "finished":
            update_job(job_id, status="processing", percent=100)

    def pp_hook(d):
        if d["status"] == "started":
            update_job(job_id, status="processing")

    opts = base_opts(url)
    opts.update({
        "outtmpl": str(DOWNLOADS / f"%(title).80s-{job_id}.%(ext)s"),
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [pp_hook],
    })
    if item:  # çoklu gönderide bilgi alınırken seçilen öğe (ör. Instagram'da ilk video)
        opts["playlist_items"] = str(item)

    if fmt == "mp3":
        # TikTok'un ayrı "audio" kaydı paylaşıma eklenen müzik; videonun kendi sesi için videolu biçimi al.
        # Vimeo'nun DASH kayıtları DRM korumalı olabiliyor; önce HLS (m3u8) kayıtlarını dene.
        opts["format"] = ("b" if is_tiktok(url) else
                          "ba[protocol^=m3u8]/b[protocol^=m3u8]/bestaudio/best" if platform(url) == "vimeo" else
                          # SoundCloud'un 30 sn'lik önizleme kayıtlarını hiçbir zaman alma.
                          "ba[format_id!*=preview]/b[format_id!*=preview]" if platform(url) == "soundcloud" else
                          "bestaudio/best")
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                                   "preferredquality": str(quality or "192")}]
    elif platform(url) == "x":
        # X'in "http-*" kayıtları ses ve görüntüyü birlikte içeren hazır H.264 mp4'ler; birleştirme gerekmez.
        h = f"[height<={int(quality)}]" if quality and str(quality).isdigit() else ""
        opts["format"] = f"b{h}[protocol=https]/b{h}/bv*{h}+ba/b"
        opts["merge_output_format"] = "mp4"
        opts["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}]
    elif platform(url) == "vimeo":
        # DASH kayıtları DRM korumalı olabiliyor; önce HLS'teki H.264 görüntü ve AAC sesi birleştir.
        h = f"[height<={int(quality)}]" if quality and str(quality).isdigit() else ""
        opts["format"] = f"bv*{h}[protocol^=m3u8]+ba[protocol^=m3u8]/b{h}[protocol^=m3u8]/bv*{h}+ba/b{h}/b"
        opts["merge_output_format"] = "mp4"
        opts["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}]
    elif is_tiktok(url):
        # Dikey videolarda "720p" gibi sınırlar yanıltıcı: en iyisini al, her oynatıcıda açılan H.264'ü tercih et.
        opts["format"] = "b"
        opts["format_sort"] = ["vcodec:h264"]
        opts["merge_output_format"] = "mp4"
        opts["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}]
    else:
        h = f"[height<={int(quality)}]" if quality and str(quality).isdigit() else ""
        # Önce mp4 uyumlu (h264/aac) akışlar, yoksa en iyisi; sonuç her durumda mp4.
        opts["format"] = (f"bv*{h}[vcodec^=avc1]+ba[ext=m4a]/bv*{h}[ext=mp4]+ba[ext=m4a]/"
                          f"bv*{h}+ba/b{h}/b")
        opts["merge_output_format"] = "mp4"
        opts["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}]

    if start is not None or end is not None:
        opts["download_ranges"] = download_range_func(None, [(start or 0, end if end is not None else float("inf"))])
        opts["force_keyframes_at_cuts"] = True  # kesimin tam istenen saniyeden olması için

    try:
        with open_ydl(opts) as ydl:
            ydl.download([ytdlp_url(url)])
        files = sorted(DOWNLOADS.glob(f"*-{job_id}.*"), key=lambda p: p.stat().st_mtime, reverse=True)
        files = [f for f in files if f.suffix.lower() in (".mp3", ".mp4")] or files
        if not files:
            raise RuntimeError("Dosya oluşturulamadı.")
        f = files[0]
        nice = f.name.replace(f"-{job_id}", "")
        update_job(job_id, status="done", percent=100, file=f.name, filename=nice)
    except Exception as e:  # noqa: BLE001
        for leftover in DOWNLOADS.glob(f"*-{job_id}.*"):  # yarım kalan dosyaları temizle
            leftover.unlink(missing_ok=True)
        update_job(job_id, status="error", error=clean_error(e, url))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, data, code=200):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def allowed(self):
        """Sadece bu bilgisayardan ve bilinen adreslerden gelen isteklere izin ver."""
        if self.client_address[0] not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            return False
        host = (self.headers.get("Host") or "").lower()
        host = host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]"
        return host in ALLOWED_HOSTS

    def same_origin_json(self):
        """POST isteği gerçekten bizim sayfamızdan mı geliyor? (CSRF koruması)

        Başka bir site, tarayıcı üzerinden 127.0.0.1'e "basit" bir POST gönderebilir. Host başlığı o zaman
        da 127.0.0.1 olduğu için allowed() bunu durdurmaz. Bu yüzden ayrıca bakıyoruz:
        - Origin başlığı (tarayıcı her POST'ta ekler, sayfa değiştiremez) bizim adreslerimizden biri olmalı.
        - Content-Type application/json olmalı. Başka bir site bunu ancak tarayıcının önce izin sorduğu
          (preflight/OPTIONS) bir istekle gönderebilir; biz OPTIONS'a izin vermediğimiz için istek hiç gelmez.
        """
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return False
        origin = self.headers.get("Origin")
        if origin is None:  # tarayıcı dışı araçlar (curl vb.) Origin göndermez; zaten yalnızca bu bilgisayardan
            return True
        host = urlsplit(origin).hostname or ""
        return host in ALLOWED_HOSTS or f"[{host}]" in ALLOWED_HOSTS

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionError, BrokenPipeError):
            pass

    def parse_request(self):
        ok = super().parse_request()
        if ok and not self.allowed():
            self.send_error(403, "Forbidden")
            return False
        return ok

    def do_GET(self):
        if self.path == "/api/ping":
            return self.send_json({"app": "yt-indirici"})
        if self.path in ("/", "/index.html"):
            body = (BASE / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/api/job/"):
            job_id = self.path.rsplit("/", 1)[-1]
            with JOBS_LOCK:
                job = dict(JOBS.get(job_id) or {})
            self.send_json(job or {"status": "error", "error": "İş bulunamadı"}, 200 if job else 404)
        elif self.path.startswith("/file/"):
            job_id = self.path.rsplit("/", 1)[-1]
            with JOBS_LOCK:
                job = dict(JOBS.get(job_id) or {})
            path = DOWNLOADS / job.get("file", "") if job.get("file") else None
            if not path or not path.is_file():
                return self.send_json({"error": "Dosya yok"}, 404)
            ctype = "audio/mpeg" if path.suffix == ".mp3" else "video/mp4"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(path.stat().st_size))
            self.send_header("Content-Disposition",
                             f"attachment; filename=\"download{path.suffix}\"; filename*=UTF-8''{quote(job['filename'])}")
            self.end_headers()
            with open(path, "rb") as fh:
                while chunk := fh.read(1 << 20):
                    self.wfile.write(chunk)
        else:
            self.send_json({"error": "Bulunamadı"}, 404)

    def do_POST(self):
        if not self.same_origin_json():
            return self.send_json({"error": "İzin verilmeyen istek"}, 403)
        url = ""
        try:
            data = self.read_json()
            if self.path == "/api/quit":
                self.send_json({"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            url = (data.get("url") or "").strip()
            if not url:
                return self.send_json({"error": "Bağlantı boş"}, 400)
            if self.path == "/api/info":
                return self.send_json(get_info(url))
            if self.path == "/api/download":
                fmt = "mp3" if data.get("format") == "mp3" else "mp4"
                if fmt == "mp4" and platform(url) in AUDIO_ONLY_PLATFORMS:
                    return self.send_json({"error": "Bu sitede yalnızca ses var; MP3 olarak indir."}, 400)
                start, end = parse_time(data.get("start")), parse_time(data.get("end"))
                if start is not None and end is not None and end <= start:
                    return self.send_json({"error": "Bitiş zamanı başlangıçtan sonra olmalı"}, 400)
                base_opts(url)  # ayar hatası varsa iş başlamadan bildir
                job_id = uuid.uuid4().hex[:8]
                with JOBS_LOCK:
                    JOBS[job_id] = {"status": "starting", "percent": 0, "created": time.time()}
                threading.Thread(target=run_job, daemon=True,
                                 args=(job_id, url, fmt, data.get("quality"), start, end, parse_item(data.get("item")))).start()
                return self.send_json({"job": job_id})
            self.send_json({"error": "Bulunamadı"}, 404)
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": clean_error(e, url)}, 500)


def make_url(port):
    host = DOMAIN or "127.0.0.1"
    return f"http://{host}" + ("" if port == 80 else f":{port}")


def already_running():
    """Uygulama zaten açıksa adresini döndürür."""
    import urllib.request

    for port in (80, FALLBACK_PORT):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1) as r:
                if json.load(r).get("app") == "yt-indirici":
                    return make_url(port)
        except Exception:  # noqa: BLE001
            pass
    return None


def bind_server():
    if os.environ.get("PORT"):
        candidates = [("127.0.0.1", int(os.environ["PORT"]))]
    elif DOMAIN:
        # 80 portu: adresin sonuna port yazmaya gerek kalmaz. macOS'ta normal kullanıcı 80'i yalnızca
        # 0.0.0.0'da açabiliyor; dışarıdan gelen istekler zaten Handler.allowed() ile reddediliyor.
        candidates = [("127.0.0.1", 80), ("0.0.0.0", 80), ("127.0.0.1", FALLBACK_PORT)]
    else:
        candidates = [("127.0.0.1", FALLBACK_PORT)]
    for addr in candidates:
        try:
            return ThreadingHTTPServer(addr, Handler)
        except OSError:
            continue
    return None


def main():
    running = already_running()
    server = None if running else bind_server()
    if server is None:
        if running and not os.environ.get("NO_BROWSER"):
            webbrowser.open(running)
        if not running:
            print("Uygun bir port açılamadı.")
        return
    url = make_url(server.server_address[1])
    print(f"Web İndirici çalışıyor: {url}")
    print(f"Dosyalar ayrıca buraya kaydedilir: {DOWNLOADS}")
    print("Kapatmak için sayfadaki 'Uygulamayı kapat' düğmesini kullanın (veya Ctrl+C).")
    if not os.environ.get("NO_BROWSER"):
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
