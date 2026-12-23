"""One active job; recoverable across HTTP disconnects on the same instance.

Render Free storage is ephemeral. Results are private opaque-ID records,
expire after 24 hours, and may disappear when the instance restarts.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)
TTL_SECONDS = 24 * 60 * 60
MAX_RESULTS = 20
MAX_RESULT_CHARS = 1_500_000


class JobBusy(Exception):
    pass


class JobConflict(Exception):
    pass


class JobStore:
    def __init__(self, directory: Path, processor):
        self.directory = directory
        self.processor = processor
        self.lock = threading.RLock()
        self.active_id = None

    @staticmethod
    def valid_id(job_id):
        return isinstance(job_id, str) and re.fullmatch(r"[a-f0-9]{32}", job_id) is not None

    def _read(self, job_id):
        if not self.valid_id(job_id):
            return None
        try:
            return json.loads((self.directory / f"{job_id}.json").read_text())
        except FileNotFoundError:
            return None

    def _write(self, record):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.directory / f"{record['job_id']}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False))
        tmp.chmod(0o600)
        tmp.replace(path)

    def _public(self, record):
        return {k: v for k, v in record.items() if k != "url_hash"}

    def _clean(self):
        if not self.directory.exists():
            return
        files = sorted(self.directory.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
        now = time.time()
        for i, path in enumerate(files):
            if path.stem != self.active_id and (i >= MAX_RESULTS or now - path.stat().st_mtime > TTL_SECONDS):
                path.unlink(missing_ok=True)

    def get(self, job_id):
        with self.lock:
            self._clean()
            state = self._read(job_id)
            if state is None:
                return None
            if state["state"] == "running" and self.active_id != job_id:
                state.update(state="failed", message="Сервер перезапустился до завершения разбора. Запусти выпуск снова.")
                self._write(state)
            return self._public(state)

    def start(self, job_id, url):
        fingerprint = hashlib.sha256(url.encode()).hexdigest()
        with self.lock:
            self._clean()
            existing = self._read(job_id)
            if existing is not None:
                if existing["url_hash"] != fingerprint:
                    raise JobConflict
                return self.get(job_id)
            if self.active_id is not None:
                raise JobBusy
            record = {"job_id": job_id, "url_hash": fingerprint, "state": "running", "message": "Выпуск принят в обработку."}
            self._write(record)
            self.active_id = job_id
            try:
                threading.Thread(target=self._run, args=(record, url), daemon=True, name="podcast-job").start()
            except Exception:
                self.active_id = None
                record.update(state="failed", message="Не удалось запустить обработку.")
                self._write(record)
                raise
            return self._public(record.copy())

    def _run(self, record, url):
        def progress(message):
            with self.lock:
                record["message"] = message
                self._write(record)
        try:
            html = self.processor(url, progress)
            if not isinstance(html, str) or not html.strip() or len(html) > MAX_RESULT_CHARS:
                raise RuntimeError("Разбор пустой или слишком большой.")
            with self.lock:
                record.update(state="complete", message="Готово.", summary_html=html)
                self._write(record)
        except Exception as exc:
            log.warning("Podcast job failed: %s", type(exc).__name__)
            # Operational RuntimeErrors are selected by the app; do not expose raw API errors.
            message = str(exc) if isinstance(exc, RuntimeError) else "Не удалось обработать выпуск. Попробуй другую аудиоссылку."
            with self.lock:
                record.update(state="failed", message=message)
                try:
                    self._write(record)
                except OSError:
                    log.error("Failed to save podcast job error")
        finally:
            with self.lock:
                self.active_id = None
