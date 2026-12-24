"""Personal podcast brief agent. One public episode URL -> a personalized Russian brief."""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse

import imageio_ffmpeg
import bleach
import markdown
import requests
from bs4 import BeautifulSoup, NavigableString, Tag
from docx import Document
from docx.shared import Cm, Pt
from flask import Flask, jsonify, render_template, request, send_file
from openai import OpenAI, NotFoundError
from yt_dlp import YoutubeDL
from jobs import JobStore, JobBusy, JobConflict

app = Flask(__name__)

SUMMARY_PROMPT = """Ты — персональный агент Даши по смысловой обработке подкастов и интервью.
Не пересказывай выпуск. Отфильтруй его через её реальные цели и стиль мышления.

Контекст: Даша развивает MOOGREEN и сейчас особенно нуждается в практических решениях
для вывода MOOGREEN PRO в реальные B2B-продажи. Ей важны системное мышление, причинные
связи, прозрачное разделение факта, вывода и гипотезы. Она не любит банальности,
самопрезентацию и советы без границ применимости. Приоритет: бизнес, затем саморазвитие,
затем здоровье. Цель — рост прибыли, более быстрые качественные решения, предотвращение
дорогих ошибок и меньшая операционная нагрузка на собственника.

Пиши по-русски, компактно и удобно для первого экрана телефона. Используй ровно этот формат:

[Название / гость]

Главное за 30 секунд
— один наиболее ценный вывод именно для Даши.

Стоит забрать
1. … — почему это важно именно ей.
2. … — почему это важно именно ей.
3. … — почему это важно именно ей.

Применение
— до 3 конкретных действий или решений. Если действий нет: «сохраняем как мыслительную модель, действий сейчас не требуется».

Проверка на прочность
— Факт: только проверяемое или прямо сказанное в выпуске, с указанием, если это утверждение гостя.
— Обоснованная интерпретация: …
— Спорное / требует проверки: …

Детали и таймкоды
— только важные фрагменты. Указывай таймкоды лишь если они есть во входном тексте; не выдумывай.

Вердикт: [обязательно / выборочно / можно пропустить].
"""

# Strict v2: source fidelity first, MOOGREEN implications second.
SUMMARY_PROMPT = """Ты — личный аналитик Даши. Сначала точно объясни разговор, только затем анализируй применимость.
MOOGREEN PRO — самостоятельное B2B-направление для wellness-пространств; не подменяй его розничным каналом.
Не приписывай Даше слова ведущей/гостя. Не выдавай свои планы за слова выпуска. Не выдумывай цифры, сроки, условия, таймкоды или цитаты.

Пиши по-русски, в Markdown, короткими блоками для телефона. Ровно такой порядок:

# [Название / гость]
## Коротко: о чём разговор
3–4 простые строки: кто, какую проблему обсуждают, позиция гостя, итог. Затем: «Читать дальше стоит, если…».
## Краткий лог разговора
6–10 хронологических пунктов: вопрос/тема → ответ, пример, возражение или поворот. Таймкод только если он дан во входе; иначе не ставь.
## Главное из беседы
Таблица Markdown: `Тезис гостя | Основание в разговоре | Статус`.
Статус: `сказано гостем`, `кейс/мнение`, `не доказано`.
## Суть в трёх идеях
Только наиболее ценные идеи из источника.
## Карта решений для MOOGREEN PRO
Таблица: `Идея из выпуска | Применимость | Риск/ограничение | Что проверить`.
Не подразумевай, что описанный канал — правильная стратегия для MOOGREEN.
## Для MOOGREEN: стратегия, гипотезы, предложения
— Стратегический вывод: влияет / не влияет / рано решать — и почему.
— Гипотезы для проверки: до 3.
— Предложения: до 3, каждое помечай `предложение агента`.
— Не делать сейчас: до 3.
— Недостающие данные до решения: до 3.
## Источник и проверяемость
Короткие цитаты лишь дословно и только при уверенности. Укажи, если таймкоды недоступны.
Вердикт: обязательно / выборочно / можно пропустить.
"""


def title_from_url(url: str) -> str:
    host = urlparse(url).netloc.removeprefix("www.")
    return f"Выпуск с {host}"


def direct_mave_audio_url(url: str) -> str | None:
    """Extract the active episode's MP3 from a public Mave episode page."""
    if not urlparse(url).netloc.endswith("mave.digital"):
        return None
    response = requests.get(url, timeout=60, headers={"User-Agent": "Mozilla/5.0"})
    response.raise_for_status()
    match = re.search(
        r"storage/podcasts/[^\"\\]+/episodes/[^\"\\]+\.mp3",
        response.text,
    )
    if not match:
        return None
    return f"https://cdn.mave.digital/{match.group(0)}"


# Bound input well below the free Render instance's 2 GB temporary disk.
MAX_SOURCE_BYTES = 320 * 1024 * 1024
MAX_WORK_BYTES = 600 * 1024 * 1024
MAX_DURATION_SECONDS = 6 * 60 * 60
SIZE_ERROR = "Выпуск слишком большой для бесплатного сервиса. Пришли прямую ссылку на аудио или более компактную версию."


class SourceTooLarge(RuntimeError):
    pass


def check_size(size: int | float | None) -> None:
    if size is not None and size > MAX_SOURCE_BYTES:
        raise SourceTooLarge(SIZE_ERROR)


def download_direct_audio(url: str, directory: Path) -> Path:
    target = directory / "source.mp3"
    with requests.get(url, timeout=(15, 60), stream=True) as response:
        response.raise_for_status()
        length = response.headers.get("Content-Length")
        if length and length.isdigit():
            check_size(int(length))
        written = 0
        with target.open("wb") as stream:
            for chunk in response.iter_content(1024 * 1024):
                written += len(chunk)
                check_size(written)
                stream.write(chunk)
    return target


def download_audio(url: str, directory: Path) -> Path:
    """Prefer audio only; if unavailable use one low-quality, size-bounded AV stream."""
    mave_audio = direct_mave_audio_url(url)
    if mave_audio:
        return download_direct_audio(mave_audio, directory)
    if re.search(r"\.(mp3|m4a|wav|webm)(?:$|[?&])", url, re.I):
        return download_direct_audio(url, directory)
    output = str(directory / "source.%(ext)s")
    oversized = False
    last_check = 0.0

    def guard(progress):
        nonlocal oversized, last_check
        try:
            for key in ("downloaded_bytes", "total_bytes", "total_bytes_estimate"):
                check_size(progress.get(key))
            now = time.monotonic()
            if now - last_check > 1:
                last_check = now
                check_size(sum(f.stat().st_size for f in directory.iterdir() if f.is_file()))
        except SourceTooLarge:
            oversized = True
            raise

    def duration_filter(info, *, incomplete=False):
        if (info.get("duration") or 0) > MAX_DURATION_SECONDS:
            return "Выпуск длиннее шести часов; пришли отдельные части."
        return None

    options = {
        "outtmpl": output,
        "format": "bestaudio[abr<=128]/worstaudio/worst[height<=360][acodec!=none]/worst[acodec!=none]",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 60,
        "retries": 2,
        "fragment_retries": 2,
        "max_filesize": MAX_SOURCE_BYTES,
        "progress_hooks": [guard],
        "match_filter": duration_filter,
    }
    try:
        with YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=True)
            if info is None:
                raise RuntimeError("Площадка не отдала подходящий аудиопоток.")
            requested = info.get("requested_downloads", [])
            for item in requested or [info]:
                check_size(item.get("filesize") or item.get("filesize_approx"))
                if item.get("filepath"):
                    path = Path(item["filepath"])
                    if path.is_file() and path.parent == directory and path.stat().st_size > 0:
                        check_size(path.stat().st_size)
                        return path
    except SourceTooLarge:
        raise
    except Exception as extraction_error:
        if oversized:
            raise SourceTooLarge(SIZE_ERROR) from extraction_error
        raise RuntimeError(
            "Не удалось получить аудио по этой ссылке. Площадка могла ограничить доступ; "
            "попробуй прямую ссылку на аудио или официальное зеркало."
        ) from extraction_error
    files = [f for f in directory.glob("source.*") if f.is_file()
             and not f.name.endswith((".part", ".ytdl", ".temp"))
             and ".part-" not in f.name and f.stat().st_size > 0]
    if len(files) != 1:
        raise RuntimeError("Площадка не отдала полный подходящий файл; попробуй аудиоссылку.")
    check_size(files[0].stat().st_size)
    return files[0]


def split_for_transcription(audio_path: Path, directory: Path) -> list[Path]:
    """Make small mono MP3 parts so long episodes fit the transcription upload limit."""
    output = directory / "part-%03d.mp3"
    command = [
        imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-i", str(audio_path), "-vn",
        "-ac", "1", "-ar", "16000", "-b:a", "48k", "-f", "segment",
        "-segment_time", "600", "-reset_timestamps", "1", str(output),
    ]
    # Monitor actual work files, including audio chunks; abort before filling /tmp.
    command[1:1] = ["-loglevel", "error", "-nostdin"]
    with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        deadline = time.monotonic() + 600
        try:
            while process.poll() is None:
                size = sum(f.stat().st_size for f in directory.iterdir() if f.is_file())
                if size > MAX_WORK_BYTES or len(list(directory.glob("part-*.mp3"))) > 36:
                    raise SourceTooLarge(SIZE_ERROR)
                if time.monotonic() > deadline:
                    raise RuntimeError("Подготовка аудио заняла слишком много времени.")
                time.sleep(0.5)
            if process.returncode:
                raise RuntimeError("Не удалось подготовить аудио к расшифровке.")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    parts = sorted(directory.glob("part-*.mp3"))
    if len(parts) > 36 or sum(f.stat().st_size for f in directory.iterdir() if f.is_file()) > MAX_WORK_BYTES:
        raise SourceTooLarge(SIZE_ERROR)
    if not parts:
        raise RuntimeError("Не удалось выделить звук из выпуска.")
    return parts


def transcribe(audio_path: Path, directory: Path, progress=lambda message: None) -> str:
    client = OpenAI()
    transcript_parts = []
    parts = split_for_transcription(audio_path, directory)
    model = "gpt-transcribe"
    fallback_model = "gpt-4o-mini-transcribe"
    prompt = (
        "Русский подкаст. Важные имена и термины: Даша, MOOGREEN, "
        "MOOGREEN PRO, ВкусВилл, Ozon, Wildberries, B2B."
    )
    for number, part in enumerate(parts, start=1):
        progress(f"Расшифровываю часть {number} из {len(parts)}…")
        with part.open("rb") as audio:
            try:
                result = client.audio.transcriptions.create(
                    model=model, file=audio, language="ru", prompt=prompt,
                )
            except NotFoundError:
                if model == fallback_model:
                    raise RuntimeError("Резервная модель расшифровки недоступна для этого API-ключа.")
                app.logger.warning("Transcription model unavailable (404); using fallback")
                model = fallback_model
                audio.seek(0)
                try:
                    result = client.audio.transcriptions.create(
                        model=model, file=audio, language="ru", prompt=prompt,
                    )
                except NotFoundError:
                    raise RuntimeError("Основная и резервная модели расшифровки недоступны для этого API-ключа.")
        transcript_parts.append(f"[Часть {number}]\n{result.text}")
    return "\n\n".join(transcript_parts)


def make_brief(transcript: str, title: str) -> str:
    client = OpenAI()
    model = os.environ.get("SUMMARY_MODEL", "gpt-5-mini")
    fallback_model = "gpt-4.1-mini"
    params = dict(
        instructions=SUMMARY_PROMPT,
        input=f"Название выпуска: {title}\n\nРасшифровка:\n{transcript}",
    )
    try:
        response = client.responses.create(model=model, **params)
    except NotFoundError:
        if model == fallback_model:
            raise RuntimeError("Резервная модель анализа недоступна для этого API-ключа.")
        app.logger.warning("Summary model unavailable (404); using fallback")
        try:
            response = client.responses.create(model=fallback_model, **params)
        except NotFoundError:
            raise RuntimeError("Основная и резервная модели анализа недоступны для этого API-ключа.")
    return response.output_text


def render_brief_markdown(brief: str) -> str:
    """Render the model's Markdown while allowing only safe, useful formatting."""
    rendered = markdown.markdown(brief, extensions=["tables", "sane_lists"])
    return bleach.clean(
        rendered,
        tags={
            "h1", "h2", "h3", "p", "ul", "ol", "li", "table", "thead",
            "tbody", "tr", "th", "td", "strong", "em", "blockquote", "code",
            "hr", "br", "a",
        },
        attributes={"a": ["href", "title"]},
        protocols=["http", "https"],
        strip=True,
    )


def add_inline_content(paragraph, element: Tag) -> None:
    """Copy the useful inline formatting from a safe brief HTML fragment."""
    for child in element.children:
        if isinstance(child, NavigableString):
            paragraph.add_run(str(child))
        elif child.name == "br":
            paragraph.add_run().add_break()
        elif child.name in {"strong", "b"}:
            run = paragraph.add_run(child.get_text())
            run.bold = True
        elif child.name in {"em", "i"}:
            run = paragraph.add_run(child.get_text())
            run.italic = True
        elif child.name == "code":
            run = paragraph.add_run(child.get_text())
            run.font.name = "Courier New"
        else:
            add_inline_content(paragraph, child)


def brief_docx(brief_html: str) -> BytesIO:
    """Create an editable Word document from the safe rendered brief."""
    safe_html = bleach.clean(
        brief_html,
        tags={"h1", "h2", "h3", "p", "ul", "ol", "li", "table", "thead", "tbody",
              "tr", "th", "td", "strong", "em", "blockquote", "code", "hr", "br", "a"},
        attributes={"a": ["href", "title"]}, protocols=["http", "https"], strip=True,
    )
    soup = BeautifulSoup(safe_html, "html.parser")
    document = Document()
    section = document.sections[0]
    section.top_margin = section.bottom_margin = Cm(1.7)
    section.left_margin = section.right_margin = Cm(1.8)
    normal = document.styles["Normal"]
    normal.font.name = "Arial"
    normal.font.size = Pt(10.5)

    for element in soup.contents:
        if isinstance(element, NavigableString) or not isinstance(element, Tag):
            continue
        if element.name in {"h1", "h2", "h3"}:
            level = int(element.name[1])
            document.add_heading(element.get_text(" ", strip=True), level=level)
        elif element.name == "p":
            paragraph = document.add_paragraph()
            add_inline_content(paragraph, element)
        elif element.name == "blockquote":
            paragraph = document.add_paragraph(style="Quote")
            add_inline_content(paragraph, element)
        elif element.name in {"ul", "ol"}:
            style = "List Bullet" if element.name == "ul" else "List Number"
            for item in element.find_all("li", recursive=False):
                paragraph = document.add_paragraph(style=style)
                add_inline_content(paragraph, item)
        elif element.name == "table":
            rows = element.find_all("tr")
            if not rows:
                continue
            columns = max(len(row.find_all(["th", "td"], recursive=False)) for row in rows)
            table = document.add_table(rows=0, cols=columns)
            table.style = "Table Grid"
            for row in rows:
                cells = row.find_all(["th", "td"], recursive=False)
                word_cells = table.add_row().cells
                for index, cell in enumerate(cells):
                    add_inline_content(word_cells[index].paragraphs[0], cell)
                    if cell.name == "th":
                        for run in word_cells[index].paragraphs[0].runs:
                            run.bold = True
        elif element.name == "hr":
            document.add_paragraph("—" * 28)

    output = BytesIO()
    document.save(output)
    output.seek(0)
    return output


@app.get("/")
def home():
    return render_template("index.html")


def process_episode(url: str, progress) -> str:
    with tempfile.TemporaryDirectory(prefix="podcast-audio-") as temp:
        progress("Получаю аудио…")
        audio = download_audio(url, Path(temp))
        progress("Подготавливаю звук…")
        transcript = transcribe(audio, Path(temp), progress)
        progress("Формирую разбор…")
        result = make_brief(transcript, title_from_url(url))
        return render_brief_markdown(result)


jobs = JobStore(Path(os.environ.get("PODCAST_JOB_DIR", "/tmp/podcast-jobs")), process_episode)


@app.post("/api/brief")
def brief():
    data = request.get_json(silent=True) or {}
    url = data.get("url", "")
    job_id = data.get("job_id", "")
    if not isinstance(url, str) or not url.strip().startswith(("https://", "http://")):
        return jsonify(error="Вставь полную публичную ссылку на эпизод."), 400
    if not jobs.valid_id(job_id):
        return jsonify(error="Некорректный идентификатор запроса. Обнови страницу."), 400
    if not os.environ.get("OPENAI_API_KEY"):
        return jsonify(error="В сервисе ещё не задан OPENAI_API_KEY."), 500
    try:
        state = jobs.start(job_id, url.strip())
        return jsonify(state), 202
    except JobBusy:
        return jsonify(error="Другой выпуск уже обрабатывается. Дождись его завершения."), 409
    except JobConflict:
        return jsonify(error="Этот запрос уже связан с другой ссылкой."), 409


@app.get("/api/brief/<job_id>")
def brief_status(job_id):
    state = jobs.get(job_id)
    if state is None:
        return jsonify(error="Разбор не найден. Возможно, бесплатный сервер перезапустился."), 404
    response = jsonify(state)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/api/export/docx")
def export_docx():
    brief_html = (request.json or {}).get("summary_html", "")
    if not isinstance(brief_html, str) or not brief_html.strip():
        return jsonify(error="Сначала сформируй разбор выпуска."), 400
    if len(brief_html) > 1_500_000:
        return jsonify(error="Разбор слишком большой для экспорта."), 400
    return send_file(
        brief_docx(brief_html),
        as_attachment=True,
        download_name="podcast-brief.docx",
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
