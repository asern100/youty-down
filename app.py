import json
import os
import re
import subprocess
import sys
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
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def sanitize_filename(name: str) -> str:
    name = (name or "").strip()
    name = re.sub(r'[\\/:*?"<>|]+', "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:120] or "video"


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
    start_str = (params.get("start_time") or "").strip()
    end_str = (params.get("end_time") or "").strip()
    premiere_ready = bool(params.get("premiere_ready", False))
    cookies_path = (params.get("cookies_path") or "").strip()

    try:
        os.makedirs(out_dir, exist_ok=True)
        start_sec = parse_timestamp(start_str) if start_str else None
        end_sec = parse_timestamp(end_str) if end_str else None
        if start_sec is not None and end_sec is not None and end_sec <= start_sec:
            raise ValueError("توقيت النهاية يجب أن يكون أكبر من توقيت البداية.")

        has_range = (start_sec is not None) or (end_sec is not None)
        update_job(job_id, status="downloading", stage="جاري التحضير والتنزيل...", percent=2)

        def progress_hook(d):
            st = d.get("status")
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
                update_job(
                    job_id,
                    status="downloading",
                    stage="جاري التنزيل...",
                    percent=min(92.0, round(pct, 1)),
                    speed=speed,
                    eta=eta,
                )
            elif st == "finished":
                update_job(
                    job_id,
                    status="processing",
                    stage="جاري الدمج والمعالجة بـ FFmpeg...",
                    percent=94.0,
                    speed="",
                    eta="",
                )

        # Build output template
        if custom_name:
            safe_base = sanitize_filename(custom_name)
            outtmpl = os.path.join(out_dir, f"{safe_base}.%(ext)s")
        else:
            suffix = ""
            if has_range:
                s_lbl = (start_str or "00-00").replace(":", "-")
                e_lbl = (end_str or "end").replace(":", "-")
                suffix = f" [{s_lbl}_{e_lbl}]"
            outtmpl = os.path.join(out_dir, f"%(title).90s{suffix}.%(ext)s")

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

        if has_range:
            s_val = start_sec if start_sec is not None else 0
            e_val = end_sec if end_sec is not None else 10**9
            ydl_opts["download_ranges"] = download_range_func(None, [(s_val, e_val)])
            ydl_opts["force_keyframes_at_cuts"] = True

        if mode == "mp3":
            ydl_opts["format"] = "bestaudio/best"
            ydl_opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ]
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

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if not custom_name and info and info.get("title"):
                update_job(job_id, title=info.get("title"))
            final_path = None
            if info:
                reqs = info.get("requested_downloads") or []
                if reqs and reqs[0].get("filepath"):
                    final_path = reqs[0]["filepath"]
                else:
                    cand = ydl.prepare_filename(info)
                    if mode == "mp3":
                        final_path = os.path.splitext(cand)[0] + ".mp3"
                    else:
                        mp4_cand = os.path.splitext(cand)[0] + ".mp4"
                        final_path = mp4_cand if os.path.exists(mp4_cand) else cand

        if not final_path or not os.path.exists(final_path):
            # Fallback: pick newest file in out_dir
            files = [
                os.path.join(out_dir, f)
                for f in os.listdir(out_dir)
                if os.path.isfile(os.path.join(out_dir, f))
            ]
            if files:
                final_path = max(files, key=os.path.getmtime)

        # Optional Premiere/CapCut-ready clean H.264 + AAC transcode
        if mode == "mp4" and premiere_ready and final_path and os.path.exists(final_path):
            update_job(
                job_id,
                status="processing",
                stage="جاري التجهيز للمونتاج (H.264 + AAC)...",
                percent=96.0,
            )
            tmp_enc = os.path.splitext(final_path)[0] + "_clean_tmp.mp4"
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                "-i", final_path,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart",
                tmp_enc,
            ]
            subprocess.run(cmd, check=True)
            os.replace(tmp_enc, final_path)

        size_mb = round(os.path.getsize(final_path) / (1024 * 1024), 2) if final_path and os.path.exists(final_path) else 0
        update_job(
            job_id,
            status="done",
            stage="تمّ التنزيل بنجاح!",
            percent=100.0,
            output_file=final_path,
            filename=os.path.basename(final_path) if final_path else "",
            size_mb=size_mb,
            speed="",
            eta="",
        )
    except Exception as exc:
        msg = str(exc)
        if "Sign in to confirm" in msg or "not a bot" in msg:
            msg = (
                "يوتيوب طلب تحقّق ضدّ البوتات (Sign in to confirm you're not a bot). "
                "يمكنك تزويد الأداة بملف cookies.txt من خيار «إعدادات متقدمة» أو المحاولة لاحقاً."
            )
        update_job(job_id, status="error", stage="فشل التنزيل", error=msg, speed="", eta="")


def pick_folder_dialog(initial_dir: str):
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    chosen = filedialog.askdirectory(
        initialdir=initial_dir if os.path.isdir(initial_dir) else os.path.expanduser("~"),
        title="اختر مجلد الحفظ",
    )
    root.destroy()
    return chosen or ""


def pick_file_dialog():
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    chosen = filedialog.askopenfilename(
        title="اختر ملف cookies.txt",
        filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
    )
    root.destroy()
    return chosen or ""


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
                        "أضف ملف cookies.txt من «إعدادات متقدمة» أو أعد المحاولة لاحقاً."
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
                job_id = uuid.uuid4().hex[:10]
                job = {
                    "id": job_id,
                    "url": url,
                    "title": (body.get("title") or body.get("filename") or url)[:100],
                    "mode": body.get("mode", "mp4"),
                    "quality": str(body.get("quality", "720")),
                    "range": (
                        f"{body.get('start_time') or '00:00'} → {body.get('end_time') or 'النهاية'}"
                        if (body.get("start_time") or body.get("end_time"))
                        else "كامل الفيديو"
                    ),
                    "out_dir": (body.get("out_dir") or DEFAULT_OUT_DIR).strip(),
                    "status": "queued",
                    "stage": "في قائمة الانتظار...",
                    "percent": 0.0,
                    "speed": "",
                    "eta": "",
                    "output_file": "",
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
                self._send_json(500, {"error": str(exc)})
            return

        if parsed.path == "/api/open-folder":
            try:
                body = self._read_json()
                file_path = (body.get("file_path") or "").strip()
                folder_path = (body.get("folder_path") or "").strip()
                if file_path and os.path.exists(file_path):
                    subprocess.Popen(["explorer", "/select,", os.path.normpath(file_path)])
                elif folder_path:
                    os.makedirs(folder_path, exist_ok=True)
                    os.startfile(os.path.normpath(folder_path))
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
                chosen = pick_file_dialog()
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
