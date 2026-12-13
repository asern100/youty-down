# youty-down

واجهة ويب محليّة نقيّة وسريعة (**بدون أي إعلانات**) لتنزيل وقصّ الفيديوهات والصوتيات باستخدام `yt-dlp` و`FFmpeg` مباشرةً على جهازك.

> A clean, zero-ads local web UI powered by `yt-dlp` + `FFmpeg` for downloading videos, audio (MP3), and frame-accurate trimmed clips ready for video editing.

---

## المميّزات | Features

- **100% Pure & Ad-Free** — يعمل محلياً بالكامل على `http://127.0.0.1:8787` بدون إعلانات أو نوافذ منبثقة.
- **Quality & Format Selection** — معاينة الفيديو واختيار الجودة (`4K / 2K / 1080p / 720p / 480p / 360p MP4` أو `MP3` صوت فقط).
- **Multi-Clip Trimmer (`قصّ عدّة لقطات من نفس الفيديو`)** — أضف عدّة توقيتات (`04:06-04:38`, `10:05-11:00`, ...) فينزّل الفيديو **مرّة واحدة فقط** ثم يقصّ كل اللقطات محلياً بـ FFmpeg.
- **Offline Local Video Trimmer (`✂️ قصّ فيديو محلي`)** — قصّ أي فيديو أو ملف صوتي موجود على جهازك محلياً 100% بدون إنترنت (بوضع `MP4 مونتاج` أو `نسخ سريع` أو `MP3`).
- **Edit-Ready Mode (Premiere / CapCut)** — خيار ترميز نظيف (`H.264 + AAC + faststart`) جاهز مباشرة لبرامج المونتاج.
- **Built-In Folder & File Browser + Explorer Integration** — مستعرض مجلدات وملفات مدمج مباشرة داخل الواجهة (اختصارات سريعة، الأقراص، إنشاء مجلد جديد، مع خيار نافذة ويندوز الأصلية) + رفع مباشر لملف `cookies.txt` من المتصفّح + زر «إظهار الملف» في Windows Explorer.
- **Zero Heavy Framework Dependencies** — مبني بمكتبات Python القياسية (`ThreadingHTTPServer`) + `yt-dlp` فقط.

---

## المتطلبات | Requirements

- **Python 3.10+**
- **FFmpeg** (متاح في `PATH` — على ويندوز: `winget install Gyan.FFmpeg`)

---

## التشغيل السريع | Quick Start

### Windows (بنقرة واحدة)
1. انسخ المستودع:
   ```bash
   git clone https://github.com/asern100/youty-down.git
   cd youty-down
   ```
2. اضغط مرّتين على **`start.bat`** (أو **`تشغيل_التطبيق.bat`**) — سيقوم تلقائياً بتثبيت `yt-dlp` عند أول تشغيل وفتح الواجهة في المتصفّح على:
   ```
   http://127.0.0.1:8787
   ```

### Linux / macOS / Manual
```bash
pip install -r requirements.txt
python app.py
```

---

## البنية | Project Structure

- `app.py` — الخادم المحلي (`ThreadingHTTPServer`) وواجهات API (`yt-dlp` + `FFmpeg`).
- `static/index.html` — واجهة المستخدم الداكنة النظيفة (RTL عربية).
- `start.bat` / `تشغيل_التطبيق.bat` — مشغّل سريع لويندوز.
- `requirements.txt` — الحزم المطلوبة (`yt-dlp`).
