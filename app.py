import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LIBS_DIR = os.path.join(BASE_DIR, "libs")
if os.path.isdir(LIBS_DIR) and LIBS_DIR not in sys.path:
    sys.path.insert(0, LIBS_DIR)

import yt_dlp
from yt_dlp.utils import download_range_func

HOST = "127.0.0.1"
PORT = 8787
DEFAULT_OUT_DIR = os.path.join(os.path.expanduser("~"), "Downloads", "youty-down")

jobs = {}
jobs_lock = threading.Lock()


def parse_timestamp(ts: str):
    ts = (ts or "").strip()
    if not ts:
        return None
    parts = ts.split(":")
    if not all(p.isdigit() for p in parts) or len(parts) > 3:
        raise ValueError(f"صيغة التوقيت غير صحيحة: {ts} (استعمل مثلاً 04:06 أو 01:02:15)")
    nums = [int(p) for p in parts]
    if len(nums) == 1:
        return nums[0]
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    return nums[0] * 3600 + nums[1] * 60 + nums[2]


def fmt_duration(sec):
    if sec is None:
        return "--:--"
    sec = int(float(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def sanitize_filename(name: str) -> str:
    name = (name or "").strip()
    name = re.sub(r'[\\/:*?"<>|]+', "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:120] or "clip"


def normalize_clips(raw_clips, legacy_start="", legacy_end="", legacy_name=""):
    """Validate and normalize a list of {start, end, name} clip definitions."""
    items = []
    if isinstance(raw_clips, list) and raw_clips:
        for c in raw_clips:
            st = (c.get("start") or "").strip()
            en = (c.get("end") or "").strip()
            nm = (c.get("name") or "").strip()
            if not st and not en:
                continue
            s_sec = parse_timestamp(st) if st else 0
            e_sec = parse_timestamp(en) if en else None
            if e_sec is not None and e_sec <= s_sec:
                raise ValueError(f"توقيت النهاية ({en}) يجب أن يكون أكبر من البداية ({st or '00:00'}).")
            items.append({"start": st or "00:00", "end": en, "start_sec": s_sec, "end_sec": e_sec, "name": nm})
    elif legacy_start or legacy_end:
        s_sec = parse_timestamp(legacy_start) if legacy_start else 0
        e_sec = parse_timestamp(legacy_end) if legacy_end else None
        if e_sec is not None and e_sec <= s_sec:
            raise ValueError("توقيت النهاية يجب أن يكون أكبر من توقيت البداية.")
        items.append({
            "start": legacy_start or "00:00",
            "end": legacy_end,
            "start_sec": s_sec,
            "end_sec": e_sec,
            "name": legacy_name,
        })
    return items


def cut_clip_ffmpeg(src_path: str, dst_path: str, start_sec: int, end_sec, mode: str):
    """Cut a single clip from src_path using ffmpeg.
    mode: 'premiere' (H.264+AAC), 'copy' (stream copy), or 'mp3' (192k audio).
    """
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", str(start_sec), "-i", src_path]
    if end_sec is not None:
        cmd += ["-t", str(end_sec - start_sec)]

    if mode == "mp3":
        cmd += ["-vn", "-c:a", "libmp3lame", "-b:a", "192k", dst_path]
    elif mode == "copy":
        cmd += ["-c", "copy", "-movflags", "+faststart", dst_path]
    else:
        # Clean Premiere / CapCut ready MP4
        cmd += [
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
            dst_path,
        ]
    subprocess.run(cmd, check=True)


def probe_local_media(file_path: str) -> dict:
    cmd = [
        "ffprobe", "-v", "error",
        "-print_format", "json",
        "-show_format", "-show_streams",
        file_path,
    ]
    out = subprocess.check_output(cmd).decode("utf-8", errors="replace")
    data = json.loads(out)
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    dur = float(fmt["duration"]) if fmt.get("duration") else None
    size_mb = round(os.path.getsize(file_path) / (1024 * 1024), 2)
    res = f"{v_stream.get('width')}×{v_stream.get('height')}" if v_stream and v_stream.get("width") else "ملف صوتي"
    return {
        "filename": os.path.basename(file_path),
        "folder": os.path.dirname(file_path),
        "duration": dur,
        "duration_str": fmt_duration(dur),
        "resolution": res,
        "size_mb": size_mb,
        "has_video": v_stream is not None,
    }


def update_job(job_id, **kwargs):
    with jobs_lock:
        if job_id in jobs:
            jobs[job_id].update(kwargs)


def run_download_job(job_id: str, params: dict):
    url = params["url"].strip()
    mode = params.get("mode", "mp4")
    quality = str(params.get("quality", "720"))
    out_dir = (params.get("out_dir") or DEFAULT_OUT_DIR).strip()
    custom_name = (params.get("filename") or "").strip()
    premiere_ready = bool(params.get("premiere_ready", False))
    keep_full = bool(params.get("keep_full", False))
    cookies_path = (params.get("cookies_path") or "").strip()

    temp_dir = None
    try:
        os.makedirs(out_dir, exist_ok=True)
        clips = normalize_clips(
            params.get("clips"),
            params.get("start_time") or "",
            params.get("end_time") or "",
            custom_name,
        )
        multi_clip = len(clips) >= 2
        single_clip = len(clips) == 1

        update_job(job_id, status="downloading", stage="جاري التحضير والتنزيل...", percent=2)

        def progress_hook(d):
            st = d.get("status")
            max_dl_pct = 70.0 if multi_clip else 92.0
            if st == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                pct = (downloaded / total * 100.0) if total else 0.0
                if not total and d.get("_percent_str"):
                    m = re.search(r"([\d.]+)", d["_percent_str"])
                    if m:
                        pct = float(m.group(1))
                speed = (d.get("_speed_str") or "").strip()
                eta = (d.get("_eta_str") or "").strip()
                scaled = round(pct * (max_dl_pct / 100.0), 1)
                stage_txt = (
                    "جاري تنزيل الفيديو مرّة واحدة قبل قصّ اللقطات..."
                    if multi_clip
                    else "جاري التنزيل..."
                )
                update_job(
                    job_id,
                    status="downloading",
                    stage=stage_txt,
                    percent=min(max_dl_pct, scaled),
                    speed=speed,
                    eta=eta,
                )
            elif st == "finished":
                update_job(
                    job_id,
                    status="processing",
                    stage="جاري الدمج والمعالجة بـ FFmpeg...",
                    percent=max_dl_pct + 2.0,
                    speed="",
                    eta="",
                )

        if multi_clip:
            dl_dir = out_dir if keep_full else tempfile.mkdtemp(prefix="youtydown_")
            if not keep_full:
                temp_dir = dl_dir
            base_tpl = sanitize_filename(custom_name) if custom_name else "%(title).80s"
            outtmpl = os.path.join(dl_dir, f"{base_tpl}.%(ext)s")
        elif single_clip:
            c = clips[0]
            if c["name"]:
                outtmpl = os.path.join(out_dir, f"{sanitize_filename(c['name'])}.%(ext)s")
            elif custom_name:
                outtmpl = os.path.join(out_dir, f"{sanitize_filename(custom_name)}.%(ext)s")
            else:
                s_lbl = c["start"].replace(":", "-")
                e_lbl = (c["end"] or "end").replace(":", "-")
                outtmpl = os.path.join(out_dir, f"%(title).85s [{s_lbl}_{e_lbl}].%(ext)s")
        else:
            if custom_name:
                outtmpl = os.path.join(out_dir, f"{sanitize_filename(custom_name)}.%(ext)s")
            else:
                outtmpl = os.path.join(out_dir, "%(title).95s.%(ext)s")

        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "outtmpl": outtmpl,
            "progress_hooks": [progress_hook],
            "concurrent_fragment_downloads": 8,
            "windowsfilenames": True,
            "noplaylist": True,
        }

        if cookies_path:
            if not os.path.isfile(cookies_path):
                raise ValueError(f"ملف الكوكيز غير موجود: {cookies_path}")
            ydl_opts["cookiefile"] = cookies_path

        if single_clip:
            c = clips[0]
            e_val = c["end_sec"] if c["end_sec"] is not None else 10**9
            ydl_opts["download_ranges"] = download_range_func(None, [(c["start_sec"], e_val)])
            ydl_opts["force_keyframes_at_cuts"] = True

        if mode == "mp3" and not multi_clip:
            ydl_opts["format"] = "bestaudio/best"
            ydl_opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ]
        elif mode == "mp3" and multi_clip:
            ydl_opts["format"] = "bestaudio/best"
        else:
            if quality == "best":
                fmt = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best"
            else:
                h = int(quality)
                fmt = (
                    f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
                    f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"
                )
            ydl_opts["format"] = fmt
            ydl_opts["merge_output_format"] = "mp4"

        video_title = params.get("title") or custom_name or "video"
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if info and info.get("title"):
                video_title = info["title"]
                update_job(job_id, title=video_title)
            downloaded_path = None
            if info:
                reqs = info.get("requested_downloads") or []
                if reqs and reqs[0].get("filepath"):
                    downloaded_path = reqs[0]["filepath"]
                else:
                    cand = ydl.prepare_filename(info)
                    if mode == "mp3" and not multi_clip:
                        downloaded_path = os.path.splitext(cand)[0] + ".mp3"
                    else:
                        mp4_cand = os.path.splitext(cand)[0] + ".mp4"
                        downloaded_path = mp4_cand if os.path.exists(mp4_cand) else cand

        search_dir = (out_dir if keep_full else temp_dir) if multi_clip else out_dir
        if not downloaded_path or not os.path.exists(downloaded_path):
            files = [
                os.path.join(search_dir, f)
                for f in os.listdir(search_dir)
                if os.path.isfile(os.path.join(search_dir, f))
            ]
            if files:
                downloaded_path = max(files, key=os.path.getmtime)

        output_files = []

        if multi_clip:
            total_c = len(clips)
            cut_mode = "mp3" if mode == "mp3" else ("premiere" if premiere_ready else "premiere")
            ext = ".mp3" if mode == "mp3" else ".mp4"
            base_prefix = sanitize_filename(custom_name or video_title)[:70]
            for idx, c in enumerate(clips, 1):
                pct = round(74.0 + (idx - 1) / total_c * 24.0, 1)
                update_job(
                    job_id,
                    status="processing",
                    stage=f"جاري قصّ اللقطة {idx} من {total_c} محلياً بـ FFmpeg...",
                    percent=pct,
                )
                if c["name"]:
                    fname = sanitize_filename(c["name"]) + ext
                else:
                    s_lbl = c["start"].replace(":", "-")
                    e_lbl = (c["end"] or "end").replace(":", "-")
                    fname = f"{idx:02d}_{base_prefix} [{s_lbl}_{e_lbl}]{ext}"
                dst = os.path.join(out_dir, fname)
                cut_clip_ffmpeg(downloaded_path, dst, c["start_sec"], c["end_sec"], cut_mode)
                sz = round(os.path.getsize(dst) / (1024 * 1024), 2)
                output_files.append({"path": dst, "filename": fname, "size_mb": sz})
        else:
            if mode == "mp4" and premiere_ready and downloaded_path and os.path.exists(downloaded_path):
                update_job(
                    job_id,
                    status="processing",
                    stage="جاري التجهيز للمونتاج (H.264 + AAC)...",
                    percent=96.0,
                )
                tmp_enc = os.path.splitext(downloaded_path)[0] + "_clean_tmp.mp4"
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-v", "error",
                        "-i", downloaded_path,
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                        "-c:a", "aac", "-b:a", "192k",
                        "-movflags", "+faststart",
                        tmp_enc,
                    ],
                    check=True,
                )
                os.replace(tmp_enc, downloaded_path)
            sz = round(os.path.getsize(downloaded_path) / (1024 * 1024), 2) if downloaded_path and os.path.exists(downloaded_path) else 0
            output_files.append({
                "path": downloaded_path or "",
                "filename": os.path.basename(downloaded_path) if downloaded_path else "",
                "size_mb": sz,
            })

        total_mb = round(sum(f["size_mb"] for f in output_files), 2)
        stage_done = (
            f"تمّ تنزيل وقصّ {len(output_files)} لقطات بنجاح!"
            if len(output_files) > 1
            else "تمّ التنزيل بنجاح!"
        )
        update_job(
            job_id,
            status="done",
            stage=stage_done,
            percent=100.0,
            output_file=output_files[0]["path"] if output_files else "",
            filename=output_files[0]["filename"] if len(output_files) == 1 else f"{len(output_files)} لقطات مقصوصة",
            output_files=output_files,
            size_mb=total_mb,
            speed="",
            eta="",
        )
    except Exception as exc:
        msg = str(exc)
        if "Sign in to confirm" in msg or "not a bot" in msg:
            msg = (
                "يوتيوب طلب تحقّق ضدّ البوتات (Sign in to confirm you're not a bot). "
                "يمكنك تزويد الأداة بملف cookies.txt من خيار «إعدادات متقدمة» أو استخدام تبويب «قصّ فيديو محلي»."
            )
        update_job(job_id, status="error", stage="فشل التنزيل", error=msg, speed="", eta="")
    finally:
        if temp_dir and os.path.isdir(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)


def run_local_trim_job(job_id: str, params: dict):
    src_path = (params.get("source_file") or "").strip()
    out_dir = (params.get("out_dir") or "").strip()
    cut_mode = (params.get("cut_mode") or "premiere").strip()  # premiere | copy | mp3

    try:
        if not src_path or not os.path.isfile(src_path):
            raise ValueError("الملف المحلي غير موجود، الرجاء اختيار فيديو صالح.")
        if not out_dir:
            out_dir = os.path.dirname(src_path)
        os.makedirs(out_dir, exist_ok=True)

        clips = normalize_clips(params.get("clips"))
        if not clips:
            raise ValueError("الرجاء إضافة توقيت واحد على الأقل (من / إلى) للقصّ.")

        src_base = sanitize_filename(os.path.splitext(os.path.basename(src_path))[0])[:70]
        src_ext = os.path.splitext(src_path)[1].lower() or ".mp4"
        out_ext = ".mp3" if cut_mode == "mp3" else (src_ext if cut_mode == "copy" else ".mp4")

        total_c = len(clips)
        output_files = []
        for idx, c in enumerate(clips, 1):
            pct = round(10.0 + (idx - 1) / total_c * 85.0, 1)
            update_job(
                job_id,
                status="processing",
                stage=f"جاري قصّ اللقطة {idx} من {total_c} محلياً...",
                percent=pct,
            )
            if c["name"]:
                fname = sanitize_filename(c["name"]) + out_ext
            else:
                s_lbl = c["start"].replace(":", "-")
                e_lbl = (c["end"] or "end").replace(":", "-")
                fname = f"{idx:02d}_{src_base} [{s_lbl}_{e_lbl}]{out_ext}"
            dst = os.path.join(out_dir, fname)
            if os.path.abspath(dst) == os.path.abspath(src_path):
                dst = os.path.join(out_dir, f"cut_{fname}")
                fname = os.path.basename(dst)
            cut_clip_ffmpeg(src_path, dst, c["start_sec"], c["end_sec"], cut_mode)
            sz = round(os.path.getsize(dst) / (1024 * 1024), 2)
            output_files.append({"path": dst, "filename": fname, "size_mb": sz})

        total_mb = round(sum(f["size_mb"] for f in output_files), 2)
        update_job(
            job_id,
            status="done",
            stage=f"تمّ قصّ {len(output_files)} لقطة محلياً بنجاح!",
            percent=100.0,
            output_file=output_files[0]["path"],
            filename=output_files[0]["filename"] if len(output_files) == 1 else f"{len(output_files)} لقطات مقصوصة",
            output_files=output_files,
            size_mb=total_mb,
        )
    except Exception as exc:
        update_job(job_id, status="error", stage="فشل القصّ المحلي", error=str(exc))


MEDIA_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".mp3", ".m4a", ".wav", ".flac", ".ogg"}


def get_windows_drives():
    if os.name != "nt":
        return ["/"]
    drives = []
    for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        d = f"{ch}:\\"
        if os.path.exists(d):
            drives.append(d)
    return drives


def get_quick_shortcuts():
    home = os.path.expanduser("~")
    candidates = [
        ("⬇️ التنزيلات", os.path.join(home, "Downloads")),
        ("📄 المستندات", os.path.join(home, "Documents")),
        ("🖥️ سطح المكتب", os.path.join(home, "Desktop")),
        ("🏠 الرئيسية", home),
    ]
    return [{"label": lbl, "path": p} for lbl, p in candidates if os.path.isdir(p)]


def list_directory(path: str, mode: str = "folder") -> dict:
    target = (path or "").strip()
    if target and os.path.isfile(target):
        target = os.path.dirname(target)
    if not target or not os.path.isdir(target):
        target = DEFAULT_OUT_DIR if os.path.isdir(DEFAULT_OUT_DIR) else os.path.expanduser("~")
    target = os.path.abspath(target)

    parent = os.path.dirname(target)
    if parent == target:
        parent = ""

    dirs = []
    files = []
    try:
        with os.scandir(target) as it:
            for entry in it:
                name = entry.name
                if name.startswith(".") or name in ("$RECYCLE.BIN", "System Volume Information"):
                    continue
                try:
                    is_dir = entry.is_dir()
                except OSError:
                    continue
                if is_dir:
                    dirs.append({"name": name, "path": entry.path, "is_dir": True, "size_mb": None})
                elif mode != "folder":
                    ext = os.path.splitext(name)[1].lower()
                    if mode == "media" and ext not in MEDIA_EXTS:
                        continue
                    if mode == "cookies" and ext != ".txt":
                        continue
                    try:
                        sz = round(entry.stat().st_size / (1024 * 1024), 2)
                    except OSError:
                        sz = 0
                    files.append({"name": name, "path": entry.path, "is_dir": False, "size_mb": sz})
    except PermissionError:
        raise ValueError("لا توجد صلاحية لقراءة هذا المجلد.")

    dirs.sort(key=lambda x: x["name"].lower())
    files.sort(key=lambda x: x["name"].lower())
    return {
        "path": target,
        "parent": parent,
        "drives": get_windows_drives(),
        "shortcuts": get_quick_shortcuts(),
        "entries": dirs + files,
    }


def _run_ps_dialog(ps_script: str) -> str:
    """Run a Windows STA PowerShell dialog in a subprocess (thread-safe)."""
    if os.name != "nt":
        return ""
    wrapped = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; " + ps_script
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Sta", "-WindowStyle", "Hidden", "-Command", wrapped],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    return (res.stdout or "").strip()


def pick_folder_dialog(initial_dir: str):
    start_dir = initial_dir if (initial_dir and os.path.isdir(initial_dir)) else os.path.expanduser("~")
    escaped = start_dir.replace("'", "''")
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$owner = New-Object System.Windows.Forms.Form; $owner.TopMost = $true; $owner.StartPosition = 'CenterScreen'; "
        "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
        "$dlg.Description = 'اختر مجلد الحفظ'; "
        f"$dlg.SelectedPath = '{escaped}'; "
        "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }; "
        "$owner.Dispose()"
    )
    return _run_ps_dialog(ps)


def pick_file_dialog(title: str, filter_str: str):
    t_esc = title.replace("'", "''")
    f_esc = filter_str.replace("'", "''")
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$owner = New-Object System.Windows.Forms.Form; $owner.TopMost = $true; $owner.StartPosition = 'CenterScreen'; "
        "$dlg = New-Object System.Windows.Forms.OpenFileDialog; "
        f"$dlg.Title = '{t_esc}'; "
        f"$dlg.Filter = '{f_esc}'; "
        "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.FileName }; "
        "$owner.Dispose()"
    )
    return _run_ps_dialog(ps)


class AppHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send_json(self, code: int, data: dict):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            html_path = os.path.join(BASE_DIR, "static", "index.html")
            with open(html_path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if parsed.path == "/api/config":
            self._send_json(200, {"default_out_dir": DEFAULT_OUT_DIR})
            return

        if parsed.path == "/api/jobs":
            with jobs_lock:
                items = sorted(jobs.values(), key=lambda x: x["created_at"], reverse=True)
            self._send_json(200, {"jobs": items})
            return

        self.send_error(404)

    def do_POST(self):
        parsed = urlparse(self.path)

        if parsed.path == "/api/info":
            try:
                body = self._read_json()
                url = (body.get("url") or "").strip()
                cookies_path = (body.get("cookies_path") or "").strip()
                if not url:
                    self._send_json(400, {"error": "الرجاء لصق رابط الفيديو أولاً."})
                    return
                opts = {"quiet": True, "no_warnings": True, "noplaylist": True}
                if cookies_path:
                    if not os.path.isfile(cookies_path):
                        self._send_json(400, {"error": "ملف الكوكيز غير موجود."})
                        return
                    opts["cookiefile"] = cookies_path
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                heights = sorted(
                    {
                        int(f["height"])
                        for f in (info.get("formats") or [])
                        if f.get("height") and f.get("vcodec") != "none"
                    },
                    reverse=True,
                )
                standard = [h for h in [2160, 1440, 1080, 720, 480, 360] if any(x >= h for x in heights)]
                if not standard and heights:
                    standard = heights[:4]
                self._send_json(
                    200,
                    {
                        "title": info.get("title") or "فيديو بدون عنوان",
                        "channel": info.get("channel") or info.get("uploader") or "",
                        "duration": info.get("duration"),
                        "duration_str": fmt_duration(info.get("duration")),
                        "thumbnail": info.get("thumbnail") or "",
                        "view_count": info.get("view_count"),
                        "qualities": standard,
                    },
                )
            except Exception as exc:
                msg = str(exc)
                if "Sign in to confirm" in msg or "not a bot" in msg:
                    msg = (
                        "يوتيوب طلب تحقّق ضدّ البوتات (Sign in to confirm you're not a bot). "
                        "أضف ملف cookies.txt من «إعدادات متقدمة» أو استخدم تبويب «قصّ فيديو محلي»."
                    )
                self._send_json(500, {"error": msg})
            return

        if parsed.path == "/api/download":
            try:
                body = self._read_json()
                url = (body.get("url") or "").strip()
                if not url:
                    self._send_json(400, {"error": "الرجاء إدخال رابط الفيديو."})
                    return
                clips = normalize_clips(
                    body.get("clips"),
                    body.get("start_time") or "",
                    body.get("end_time") or "",
                    body.get("filename") or "",
                )
                if len(clips) >= 2:
                    range_lbl = f"{len(clips)} لقطات من نفس الفيديو"
                elif len(clips) == 1:
                    range_lbl = f"{clips[0]['start']} → {clips[0]['end'] or 'النهاية'}"
                else:
                    range_lbl = "كامل الفيديو"

                job_id = uuid.uuid4().hex[:10]
                job = {
                    "id": job_id,
                    "kind": "download",
                    "url": url,
                    "title": (body.get("title") or body.get("filename") or url)[:100],
                    "mode": body.get("mode", "mp4"),
                    "quality": str(body.get("quality", "720")),
                    "range": range_lbl,
                    "out_dir": (body.get("out_dir") or DEFAULT_OUT_DIR).strip(),
                    "status": "queued",
                    "stage": "في قائمة الانتظار...",
                    "percent": 0.0,
                    "speed": "",
                    "eta": "",
                    "output_file": "",
                    "output_files": [],
                    "filename": "",
                    "size_mb": 0,
                    "error": "",
                    "created_at": time.time(),
                }
                with jobs_lock:
                    jobs[job_id] = job
                t = threading.Thread(target=run_download_job, args=(job_id, body), daemon=True)
                t.start()
                self._send_json(200, {"job_id": job_id, "job": job})
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
            return

        if parsed.path == "/api/local-info":
            try:
                body = self._read_json()
                path = (body.get("path") or "").strip()
                if not path or not os.path.isfile(path):
                    self._send_json(400, {"error": "الملف غير موجود."})
                    return
                self._send_json(200, probe_local_media(path))
            except Exception as exc:
                self._send_json(500, {"error": f"تعذّرت قراءة معلومات الملف: {exc}"})
            return

        if parsed.path == "/api/trim-local":
            try:
                body = self._read_json()
                src = (body.get("source_file") or "").strip()
                if not src or not os.path.isfile(src):
                    self._send_json(400, {"error": "الرجاء اختيار ملف فيديو أو صوت صالح أولاً."})
                    return
                clips = normalize_clips(body.get("clips"))
                if not clips:
                    self._send_json(400, {"error": "الرجاء إضافة توقيت واحد على الأقل (من / إلى) للقصّ."})
                    return
                cut_mode = body.get("cut_mode", "premiere")
                out_dir = (body.get("out_dir") or os.path.dirname(src)).strip()
                mode_labels = {"premiere": "MP4 مونتاج", "copy": "نسخ سريع", "mp3": "MP3 صوت"}
                job_id = uuid.uuid4().hex[:10]
                job = {
                    "id": job_id,
                    "kind": "local_trim",
                    "title": f"✂️ {os.path.basename(src)}",
                    "mode": "mp3" if cut_mode == "mp3" else "mp4",
                    "quality": mode_labels.get(cut_mode, "قصّ محلي"),
                    "range": (
                        f"{len(clips)} لقطات محلية"
                        if len(clips) > 1
                        else f"{clips[0]['start']} → {clips[0]['end'] or 'النهاية'}"
                    ),
                    "out_dir": out_dir,
                    "status": "queued",
                    "stage": "جاري تحضير القصّ المحلي...",
                    "percent": 5.0,
                    "speed": "",
                    "eta": "",
                    "output_file": "",
                    "output_files": [],
                    "filename": "",
                    "size_mb": 0,
                    "error": "",
                    "created_at": time.time(),
                }
                with jobs_lock:
                    jobs[job_id] = job
                t = threading.Thread(target=run_local_trim_job, args=(job_id, body), daemon=True)
                t.start()
                self._send_json(200, {"job_id": job_id, "job": job})
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
            return

        if parsed.path == "/api/list-dir":
            try:
                body = self._read_json()
                data = list_directory(body.get("path") or "", body.get("mode") or "folder")
                self._send_json(200, data)
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
            return

        if parsed.path == "/api/mkdir":
            try:
                body = self._read_json()
                parent = (body.get("parent") or "").strip()
                name = sanitize_filename(body.get("name") or "")
                if not parent or not os.path.isdir(parent):
                    self._send_json(400, {"error": "المجلد الأب غير موجود."})
                    return
                if not name:
                    self._send_json(400, {"error": "الرجاء كتابة اسم المجلد الجديد."})
                    return
                new_path = os.path.join(parent, name)
                os.makedirs(new_path, exist_ok=True)
                self._send_json(200, {"path": new_path})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return

        if parsed.path == "/api/upload-cookies":
            try:
                body = self._read_json()
                content = body.get("content") or ""
                if not content.strip():
                    self._send_json(400, {"error": "ملف الكوكيز فارغ."})
                    return
                dst = os.path.join(BASE_DIR, ".local_cookies.txt")
                with open(dst, "w", encoding="utf-8", newline="\n") as f:
                    f.write(content)
                self._send_json(200, {"path": dst})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return

        if parsed.path == "/api/open-folder":
            try:
                body = self._read_json()
                file_path = (body.get("file_path") or "").strip()
                folder_path = (body.get("folder_path") or "").strip()
                if file_path and os.path.exists(file_path):
                    subprocess.Popen(["explorer.exe", "/select,", os.path.normpath(file_path)])
                else:
                    target = folder_path or DEFAULT_OUT_DIR
                    os.makedirs(target, exist_ok=True)
                    subprocess.Popen(["explorer.exe", os.path.normpath(target)])
                self._send_json(200, {"ok": True})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return

        if parsed.path == "/api/pick-folder":
            try:
                body = self._read_json()
                chosen = pick_folder_dialog(body.get("current") or DEFAULT_OUT_DIR)
                self._send_json(200, {"path": chosen})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return

        if parsed.path == "/api/pick-cookies":
            try:
                chosen = pick_file_dialog(
                    "اختر ملف cookies.txt",
                    "Text files (*.txt)|*.txt|All files (*.*)|*.*",
                )
                self._send_json(200, {"path": chosen})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return

        if parsed.path == "/api/pick-video":
            try:
                chosen = pick_file_dialog(
                    "اختر ملف فيديو أو صوت للقصّ",
                    "Media files (*.mp4;*.mkv;*.mov;*.webm;*.avi;*.m4v;*.mp3;*.m4a;*.wav)|*.mp4;*.mkv;*.mov;*.webm;*.avi;*.m4v;*.mp3;*.m4a;*.wav|All files (*.*)|*.*",
                )
                self._send_json(200, {"path": chosen})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return

        self.send_error(404)


def main():
    os.makedirs(DEFAULT_OUT_DIR, exist_ok=True)
    server = ThreadingHTTPServer((HOST, PORT), AppHandler)
    url = f"http://{HOST}:{PORT}"
    print(f"youty-down is running at {url}", flush=True)
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
