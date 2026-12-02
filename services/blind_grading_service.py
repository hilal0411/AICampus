"""
Blind-Grading-Studie: Logik ohne HTTP (Import, Reihenfolge, Export).

Siehe docs/blind-grading.md. Studien-Daten liegen in eigenen Tabellen
(StudyItem / StudyRating / StudyModelRating) und berühren weder echte
Abgaben noch Noten.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Optional

from sqlmodel import Session, select

import logging

from database.base import engine
from database.models import StudyItem, StudyModelEndpoint, StudyModelRating, StudyRating, User

# Spalten der Import-Datei (CSV oder JSON-Liste mit denselben Keys)
REQUIRED_FIELDS = ("task_key", "task_title", "task_description", "max_points", "answer")
OPTIONAL_FIELDS = ("model_solution", "intended_points", "error_type", "source")


class ImportError_(ValueError):
    """Fehler in der Import-Datei (mit Zeilenangabe)."""


def _to_float(value: Any, field: str, row_no: int, required: bool) -> Optional[float]:
    if value is None or str(value).strip() == "":
        if required:
            raise ImportError_(f"Zeile {row_no}: '{field}' fehlt.")
        return None
    try:
        return float(str(value).replace(",", "."))
    except ValueError:
        raise ImportError_(f"Zeile {row_no}: '{field}' ist keine Zahl ({value!r}).")


def parse_rows(raw: bytes, filename: str = "") -> list[dict]:
    """CSV (Komma oder Semikolon) oder JSON-Liste → Liste von Dicts."""
    text = raw.decode("utf-8-sig")
    if filename.lower().endswith(".json") or text.lstrip().startswith("["):
        data = json.loads(text)
        if not isinstance(data, list):
            raise ImportError_("JSON muss eine Liste von Objekten sein.")
        return data
    sample = text[:4096]
    delimiter = ";" if sample.count(";") > sample.count(",") else ","
    return list(csv.DictReader(io.StringIO(text), delimiter=delimiter))


def import_items(session: Session, course_id: int, rows: Iterable[dict]) -> tuple[int, int]:
    """Validiert alle Zeilen und legt StudyItems an (alles oder nichts).
    Antworten, die es im Kurs schon gibt (gleicher task_key + gleiche Antwort),
    werden übersprungen — doppelter Import erzeugt keine Duplikate.
    Returns: (importiert, übersprungen)"""
    existing = {(k, a) for k, a in session.exec(
        select(StudyItem.task_key, StudyItem.answer).where(StudyItem.course_id == course_id)).all()}
    items: list[StudyItem] = []
    skipped = 0
    for i, row in enumerate(rows, start=2):  # Zeile 1 = Header
        row = {k.strip(): v for k, v in row.items() if k}
        for field in REQUIRED_FIELDS:
            if field != "max_points" and not str(row.get(field) or "").strip():
                raise ImportError_(f"Zeile {i}: '{field}' fehlt.")
        max_points = _to_float(row.get("max_points"), "max_points", i, True)
        intended = _to_float(row.get("intended_points"), "intended_points", i, False)
        key = (str(row["task_key"]).strip(), str(row["answer"]))
        if key in existing:
            skipped += 1
            continue
        existing.add(key)
        if intended is not None and not (0 <= intended <= max_points):
            raise ImportError_(f"Zeile {i}: intended_points muss zwischen 0 und max_points liegen.")
        items.append(StudyItem(
            course_id=course_id,
            task_key=str(row["task_key"]).strip(),
            task_title=str(row["task_title"]).strip(),
            task_description=str(row["task_description"]),
            model_solution=str(row.get("model_solution") or ""),
            max_points=max_points,
            answer=str(row["answer"]),
            intended_points=intended,
            error_type=(str(row.get("error_type")).strip() or None) if row.get("error_type") else None,
            source=(str(row.get("source")).strip() or None) if row.get("source") else None,
        ))
    if not items and not skipped:
        raise ImportError_("Die Datei enthält keine Zeilen.")
    session.add_all(items)
    session.commit()
    return len(items), skipped


def delete_all(session: Session, course_id: int) -> int:
    """Alle Studien-Antworten eines Kurses inkl. aller Bewertungen löschen."""
    ids = list(session.exec(select(StudyItem.id).where(StudyItem.course_id == course_id)).all())
    if ids:
        for model in (StudyRating, StudyModelRating):
            for row in session.exec(select(model).where(model.item_id.in_(ids))).all():  # type: ignore[attr-defined]
                session.delete(row)
        for row in session.exec(select(StudyItem).where(StudyItem.course_id == course_id)).all():
            session.delete(row)
        session.commit()
    return len(ids)


def rows_from_course_submissions(session: Session, course_id: int) -> tuple[list[dict], dict]:
    """Abgaben eines Kurses als Studien-Zeilen (gleiches Format wie der CSV-Import).

    Pro Textaufgabe und Studierendem die letzte Abgabe mit Text. Aufgabe,
    Musterlösung und Maximalpunkte kommen aus der Aufgabe; Fehlerkategorie und
    beabsichtigte Punkte nur, falls es für die Abgabe StudySubmissionMeta gibt
    (synthetische Teststudierende). So lässt sich eine echte AICampus-Datenbank
    direkt als Studie verwenden. Echte Abgaben nur mit lokalen Modellen bewerten.
    """
    from database.models import Submission, StudySubmissionMeta, Task
    tasks = session.exec(select(Task).where(Task.course_id == course_id)
                         .where(Task.deleted_at == None)  # noqa: E711
                         .order_by(Task.display_order, Task.id)).all()
    tasks = [t for t in tasks if str(getattr(t.task_type, "value", t.task_type)).lower() == "text"]
    rows: list[dict] = []
    stats = {"tasks": 0, "without_solution": 0, "submissions": 0}
    for t in tasks:
        subs = session.exec(select(Submission).where(Submission.task_id == t.id)
                            .order_by(Submission.student_id, Submission.attempt_number.desc(),  # type: ignore[union-attr]
                                      Submission.id.desc())).all()  # type: ignore[union-attr]
        latest: dict[int, Any] = {}
        for sub in subs:
            if sub.student_id not in latest and (sub.solution or "").strip():
                latest[sub.student_id] = sub
        if not latest:
            continue
        stats["tasks"] += 1
        if not (t.model_solution or "").strip():
            stats["without_solution"] += 1
        metas = {m.submission_id: m for m in session.exec(
            select(StudySubmissionMeta).where(
                StudySubmissionMeta.submission_id.in_([s.id for s in latest.values()]))).all()}  # type: ignore[union-attr]
        for sub in latest.values():
            meta = metas.get(sub.id)
            rows.append({
                "task_key": f"task-{t.id}",
                "task_title": t.title,
                "task_description": t.description or "",
                "model_solution": t.model_solution or "",
                "max_points": t.max_points,
                "answer": sub.solution,
                "intended_points": meta.intended_points if meta else None,
                "error_type": meta.error_type if meta else None,
                "source": (meta.source if meta and meta.source else f"submission:{sub.id}"),
            })
            stats["submissions"] += 1
    return rows, stats


def rater_order(session: Session, course_id: int, rater_id: int) -> list[int]:
    """Item-IDs in einer pro Tutor:in festen, zufälligen Reihenfolge.

    Jede:r bekommt eine andere Reihenfolge (gegen Reihenfolge-Effekte),
    die aber stabil bleibt (Reload zeigt dieselbe nächste Antwort).
    """
    ids = sorted(session.exec(select(StudyItem.id).where(StudyItem.course_id == course_id)).all())
    random.Random(f"aicampus-blind-{course_id}-{rater_id}").shuffle(ids)
    return ids


def rated_item_ids(session: Session, course_id: int, rater_id: int) -> set[int]:
    return set(session.exec(
        select(StudyRating.item_id)
        .join(StudyItem, StudyItem.id == StudyRating.item_id)
        .where(StudyItem.course_id == course_id)
        .where(StudyRating.rater_id == rater_id)
    ).all())


def item_for_rater(item: StudyItem) -> dict:
    """Nur was Tutor:innen sehen dürfen — KEINE intended_points, error_type,
    source, Modell- oder fremden Bewertungen."""
    return {
        "id": item.id,
        "task_title": item.task_title,
        "task_description": item.task_description,
        "model_solution": item.model_solution,
        "max_points": item.max_points,
        "answer": item.answer,
    }


def export_csv(session: Session, course_id: int) -> str:
    """Long-Format: eine Zeile pro Bewertung (Mensch oder Modell-Lauf)."""
    items = {i.id: i for i in session.exec(select(StudyItem).where(StudyItem.course_id == course_id)).all()}
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["item_id", "task_key", "max_points", "intended_points", "error_type", "source",
                "rater_type", "rater", "run", "prompt_version", "points", "seconds_spent", "active_seconds",
                "pauses", "comment"])
    if not items:
        return out.getvalue()
    # Tutor:innen pseudonymisiert (T1, T2, …) — Klarnamen gehören nicht in die Auswertung
    ratings = session.exec(select(StudyRating).where(StudyRating.item_id.in_(items.keys()))).all()  # type: ignore[attr-defined]
    pseudo: dict[int, str] = {}
    for r in sorted(ratings, key=lambda r: (r.rater_id, r.item_id)):
        pseudo.setdefault(r.rater_id, f"T{len(pseudo) + 1}")
    for r in ratings:
        it = items[r.item_id]
        w.writerow([it.id, it.task_key, it.max_points, it.intended_points, it.error_type, it.source,
                    "human", pseudo[r.rater_id], 1, "", r.points, r.seconds_spent, r.active_seconds,
                    r.pauses, r.comment])
    for m in session.exec(select(StudyModelRating).where(StudyModelRating.item_id.in_(items.keys()))).all():  # type: ignore[attr-defined]
        it = items[m.item_id]
        w.writerow([it.id, it.task_key, it.max_points, it.intended_points, it.error_type, it.source,
                    "model", m.model, m.run, m.prompt_version, m.points, "", "", "", m.comment])
    return out.getvalue()


def summary(session: Session, course_id: int) -> dict:
    items = session.exec(select(StudyItem).where(StudyItem.course_id == course_id)).all()
    ids = [i.id for i in items]
    ratings = session.exec(select(StudyRating).where(StudyRating.item_id.in_(ids))).all() if ids else []  # type: ignore[attr-defined]
    model_ratings = session.exec(select(StudyModelRating).where(StudyModelRating.item_id.in_(ids))).all() if ids else []  # type: ignore[attr-defined]
    per_rater: dict[int, int] = {}
    for r in ratings:
        per_rater[r.rater_id] = per_rater.get(r.rater_id, 0) + 1
    names = {u.id: u.name for u in session.exec(select(User).where(User.id.in_(per_rater.keys()))).all()} if per_rater else {}  # type: ignore[attr-defined]
    return {
        "items": len(items),
        "tasks": len({i.task_key for i in items}),
        "human_ratings": len(ratings),
        "model_ratings": len(model_ratings),
        "models": sorted({m.model for m in model_ratings}),
        "raters": [{"name": names.get(rid, f"#{rid}"), "rated": n} for rid, n in sorted(per_rater.items())],
    }


# ═══════════════════════════════════════════════════════════════════
# LLM-Läufe (gemeinsam für Oberfläche und scripts/study_run_models.py)
# ═══════════════════════════════════════════════════════════════════


NO_SOLUTION = "(Keine Musterloesung hinterlegt — bitte eigenstaendig bewerten)"


def mask_key(key: str) -> str:
    if not key:
        return ""
    return "•" * 6 + key[-4:] if len(key) > 8 else "•" * 6


def endpoint_public(ep: StudyModelEndpoint) -> dict:
    """Endpoint für die Oberfläche — API-Key nur maskiert."""
    return {"id": ep.id, "name": ep.name, "api_url": ep.api_url, "model": ep.model,
            "enabled": ep.enabled, "api_key_masked": mask_key(ep.api_key),
            "timeout_s": ep.timeout_s, "no_think": ep.no_think}


def endpoint_config(ep: StudyModelEndpoint, timeout: Optional[int] = None) -> dict:
    """LLM-Config für einen Endpoint. `no_think` ist kein OpenAI-Feld, sondern
    wird in grade_item() ausgewertet (Prompt-Suffix)."""
    return {"api_url": ep.api_url, "api_key": ep.api_key or "none", "model": ep.model,
            "timeout": timeout or ep.timeout_s or 300, "no_think": bool(ep.no_think)}


OLLAMA_NUM_CTX = 8192      # Kontextfenster für Ollama-Bewertungen (Prompt + Antwort)
OLLAMA_NUM_PREDICT = 1536  # max. Länge der Antwort (Feedback + JSON), verhindert Endlosschleifen


def _is_ollama(url: str, api_key: str = "") -> bool:
    """Ollama erkennen: Standard-Port, "ollama" in der URL oder API-Key "ollama"
    (z. B. bei einem SSH-Tunnel auf einen anderen Port)."""
    return ":11434" in url or "ollama" in url.lower() or api_key.strip().lower() == "ollama"


_BAD_ESCAPE = re.compile(r'\\(?!["\\/]|u[0-9a-fA-F]{4}|[nrt](?![A-Za-z]))')
_POINTS_RE = re.compile(r'"points"\s*:\s*"?(-?\d+(?:[.,]\d+)?)')


def _parse_grading_json(llm, text: str) -> Optional[dict]:
    r"""JSON aus einer Modellantwort lesen, tolerant gegenüber LaTeX.

    Kleine Modelle schreiben LaTeX wie \Vert oder \frac unescaped ins JSON
    (ungültig). Erst normal parsen, dann ungültige Backslashes verdoppeln,
    zuletzt nur die Punktzahl per Regex herauslesen."""
    data = llm._extract_json(text)
    if data is not None:
        return data
    data = llm._extract_json(_BAD_ESCAPE.sub(r"\\\\", text))
    if data is not None:
        return data
    m = _POINTS_RE.search(text)
    if m:
        return {"points": float(m.group(1).replace(",", ".")), "feedback": text}
    return None


async def _grade_ollama_native(llm, item: StudyItem, cfg: dict, prompt: Optional[str]) -> dict:
    """Ollama-eigene API (/api/chat) mit think=false.

    Über die OpenAI-kompatible Schnittstelle lässt sich der Denkmodus von
    Qwen3 & Co. nicht zuverlässig abschalten (/no_think wird ignoriert);
    die native API kennt dafür den Parameter "think"."""
    import httpx
    from prompts.grading_prompt import GRADING_TEXT_PROMPT_TEMPLATE
    base = cfg["api_url"].rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    rendered = llm._render_prompt(
        prompt or GRADING_TEXT_PROMPT_TEMPLATE,
        task_description=item.task_description,
        model_solution=item.model_solution or NO_SOLUTION,
        student_solution=item.answer,
        max_points=item.max_points,
        text_template="(Keine Vorlage hintergelegt)",
        previous_feedback="",
    )
    payload = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": "Du bist ein hilfsbereiter Tutor. Antworte NUR mit gueltigem JSON."},
            {"role": "user", "content": rendered},
        ],
        "stream": False,
        "think": False,
        "format": "json",
        # Ollama-Standard ist ein Kontext von 4096 Tokens. Lange Aufgaben + Musterlösungen
        # (echte Aufgaben: bis ca. 3.700 Tokens Prompt) passen dann nicht mehr und Ollama
        # schneidet den Anfang (die Anweisungen) ab → das Modell schreibt endlos → Timeout.
        # num_predict begrenzt zusätzlich die Antwortlänge, damit nichts endlos läuft.
        "options": {"temperature": llm.temperature, "num_ctx": OLLAMA_NUM_CTX,
                    "num_predict": OLLAMA_NUM_PREDICT},
    }
    async with httpx.AsyncClient(timeout=cfg.get("timeout") or 300, trust_env=False) as client:
        r = await client.post(f"{base}/api/chat", json=payload)
        if r.status_code == 400 and "think" in r.text.lower():
            payload.pop("think")  # Modell ohne Denkmodus (z. B. qwen2.5) bzw. ältere Ollama-Version
            r = await client.post(f"{base}/api/chat", json=payload)
        if r.status_code == 500 and "repeat" in r.text.lower():
            # Modell hängt sich im JSON-Modus in einer Wiederholungsschleife auf
            # ("token repeat limit reached"): einmal ohne erzwungenes JSON-Format
            # und mit leichter Wiederholungsstrafe neu versuchen; JSON wird danach
            # aus dem Text extrahiert.
            payload.pop("format", None)
            payload["options"] = {**payload["options"], "repeat_penalty": 1.15}
            r = await client.post(f"{base}/api/chat", json=payload)
        if r.status_code == 200 and "format" in payload:
            content = (r.json().get("message") or {}).get("content", "")
            if _parse_grading_json(llm, content) is None:
                # Kleine Modelle geraten im erzwungenen JSON-Modus bei LaTeX-lastigen
                # Antworten in Schleifen (z. B. endlose "\u223C") und liefern abgeschnittenes
                # JSON: einmal ohne JSON-Zwang mit Wiederholungsstrafe nachfragen.
                payload.pop("format", None)
                payload["options"] = {**payload["options"], "repeat_penalty": 1.15}
                r = await client.post(f"{base}/api/chat", json=payload)
    if r.status_code != 200:
        return {"success": False, "error": f"Ollama HTTP {r.status_code}: {r.text[:200]}"}
    content = (r.json().get("message") or {}).get("content", "")
    data = _parse_grading_json(llm, content)
    if data is None:
        return {"success": False, "error": f"Keine JSON-Antwort: {content[:200]!r}"}
    return {"success": True, "data": data}


async def grade_item(llm, item: StudyItem, cfg: dict, prompt: Optional[str] = None) -> dict:
    """Eine Antwort von einem Modell bewerten lassen (unabhängig, ohne Vor-Feedback)."""
    if cfg.get("no_think") and _is_ollama(cfg.get("api_url", ""), cfg.get("api_key", "") or ""):
        t0 = time.monotonic()
        try:
            res = await _grade_ollama_native(llm, item, cfg, prompt)
        except Exception as e:
            res = {"success": False, "error": f"{type(e).__name__}: {e}" if str(e) else type(e).__name__}
        return _finish(res, item, int((time.monotonic() - t0) * 1000))
    if cfg.get("no_think"):
        # Qwen3 & Co.: "/no_think" schaltet den langen Denk-Modus ab → deutlich schneller
        from prompts.grading_prompt import GRADING_TEXT_PROMPT_TEMPLATE
        prompt = (prompt or GRADING_TEXT_PROMPT_TEMPLATE).rstrip() + "\n\n/no_think"
    cfg = {k: v for k, v in cfg.items() if k != "no_think"}
    t0 = time.monotonic()
    try:
        res = await llm.grade_text_task(
            task_description=item.task_description,
            model_solution=item.model_solution or NO_SOLUTION,
            student_solution=item.answer,
            max_points=item.max_points,
            custom_prompt=prompt,
            previous_feedback="",
            config=cfg,
        )
    except Exception as e:  # Netzwerk/Endpoint-Fehler nicht durchreichen
        res = {"success": False, "error": str(e)}
    return _finish(res, item, int((time.monotonic() - t0) * 1000))


def _finish(res: dict, item: StudyItem, ms: int) -> dict:
    points, comment, error = None, "", None
    if res.get("success"):
        data = res.get("data") or {}
        try:
            points = max(0.0, min(float(data.get("points")), item.max_points))
        except (TypeError, ValueError):
            error = f"Keine gültige Punktzahl: {data.get('points')!r}"
        comment = str(data.get("feedback") or "")
    else:
        error = str(res.get("error") or "unbekannter Fehler")
    return {"points": points, "comment": comment, "error": error, "latency_ms": ms}


def _already_done(session: Session, item_id: int, model: str, run: int, prompt_version: str) -> bool:
    return session.exec(
        select(StudyModelRating)
        .where(StudyModelRating.item_id == item_id)
        .where(StudyModelRating.model == model)
        .where(StudyModelRating.run == run)
        .where(StudyModelRating.prompt_version == prompt_version)
        .where(StudyModelRating.points != None)  # noqa: E711 — fehlgeschlagene Läufe neu versuchen
    ).first() is not None


@dataclass
class RunJob:
    course_id: int
    total: int = 0
    done: int = 0
    skipped: int = 0
    errors: int = 0
    current: str = ""
    status: str = "running"          # running | finished | cancelled | failed
    message: str = ""
    started_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    cancel: bool = False
    task: Any = None  # asyncio.Task des Laufs (zum sofortigen Abbrechen)
    # Zeitmessung (für Anzeige "vergangen / noch ca."):
    t_start: float = field(default_factory=time.monotonic)
    t_end: Optional[float] = None
    work_s: float = 0.0            # Summe der Dauer aller NEUEN Bewertungen
    preexisting: int = 0           # beim Start schon vorhandene Läufe (werden übersprungen)

    def public(self) -> dict:
        d = {k: v for k, v in self.__dict__.items()
             if k not in ("cancel", "task", "t_start", "t_end", "work_s", "preexisting")}
        new = self.done - self.skipped
        avg = self.work_s / new if new else None
        d["elapsed_s"] = round((self.t_end or time.monotonic()) - self.t_start)
        d["avg_s"] = round(avg, 1) if avg else None
        # noch zu bewerten = Rest minus die noch nicht erreichten, schon vorhandenen Läufe
        todo = max(0, self.total - self.done - max(0, self.preexisting - self.skipped))
        d["eta_s"] = round(avg * todo) if avg and self.status == "running" else None
        d["todo_new"] = todo
        return d

    def finish(self) -> None:
        self.t_end = self.t_end or time.monotonic()

    def stop(self) -> None:
        """Sofort abbrechen — auch mitten in einem laufenden LLM-Aufruf."""
        self.cancel = True
        if self.task is not None and not self.task.done():
            self.task.cancel()


async def run_models(course_id: int, endpoints: list[tuple[str, dict]], runs: int,
                     prompt_version: str = "default", prompt: Optional[str] = None,
                     job: Optional[RunJob] = None, log=print) -> RunJob:
    """Alle Antworten eines Kurses von allen Endpoints `runs`-mal bewerten lassen.
    Bereits erfolgreiche Läufe werden übersprungen (fortsetzbar)."""
    from services.llm_service import LLMService
    llm = LLMService()
    job = job or RunJob(course_id=course_id)
    with Session(engine) as session:
        items = session.exec(select(StudyItem).where(StudyItem.course_id == course_id)).all()
        job.total = len(items) * len(endpoints) * runs
        item_ids = [i.id for i in items]
        job.preexisting = len(session.exec(
            select(StudyModelRating.id)
            .where(StudyModelRating.item_id.in_(item_ids))  # type: ignore[union-attr]
            .where(StudyModelRating.model.in_([n for n, _ in endpoints]))  # type: ignore[attr-defined]
            .where(StudyModelRating.run <= runs)
            .where(StudyModelRating.prompt_version == prompt_version)
            .where(StudyModelRating.points != None)  # noqa: E711
        ).all())
        for name, cfg in endpoints:
            for item in items:
                for run_no in range(1, runs + 1):
                    if job.cancel:
                        job.status, job.message = "cancelled", "Abgebrochen."
                        job.finish()
                        return job
                    job.current = f"{name} · Antwort {item.id} · Lauf {run_no}"
                    if _already_done(session, item.id, name, run_no, prompt_version):  # type: ignore[arg-type]
                        job.done += 1
                        job.skipped += 1
                        continue
                    t0 = time.monotonic()
                    r = await grade_item(llm, item, cfg, prompt)
                    job.work_s += time.monotonic() - t0
                    session.add(StudyModelRating(item_id=item.id, model=name, run=run_no,  # type: ignore[arg-type]
                                                 prompt_version=prompt_version, **r))
                    session.commit()
                    job.done += 1
                    if r["points"] is None:
                        job.errors += 1
                    status = (f"{r['points']:g}/{item.max_points:g}" if r["points"] is not None
                              else f"FEHLER: {r['error']}")
                    log(f"[{job.done}/{job.total}] {job.current}: {status} ({r['latency_ms']} ms)")
    job.status = "finished"
    job.finish()
    job.current = ""
    job.message = f"Fertig: {job.done - job.skipped} neue Bewertungen, {job.skipped} übersprungen, {job.errors} Fehler."
    return job


_log = logging.getLogger("blind_grading")

# Laufende Hintergrund-Jobs pro Kurs (In-Memory; reicht für den lokalen Studienbetrieb).
_JOBS: dict[int, RunJob] = {}


def get_job(course_id: int) -> Optional[RunJob]:
    return _JOBS.get(course_id)


def start_job(course_id: int, runs: int, endpoint_ids: Optional[list[int]] = None) -> RunJob:
    current = _JOBS.get(course_id)
    if current and current.status == "running":
        raise RuntimeError("Für diesen Kurs läuft bereits eine Bewertung.")
    with Session(engine) as session:
        q = select(StudyModelEndpoint).where(StudyModelEndpoint.course_id == course_id)
        eps = [e for e in session.exec(q).all()
               if (e.id in endpoint_ids if endpoint_ids else e.enabled)]
        endpoints = [(e.name, endpoint_config(e)) for e in eps]
        n_items = len(session.exec(select(StudyItem.id).where(StudyItem.course_id == course_id)).all())
    if not endpoints:
        raise RuntimeError("Keine aktiven Modelle ausgewählt.")
    if not n_items:
        raise RuntimeError("Noch keine Antworten importiert.")
    job = RunJob(course_id=course_id, total=n_items * len(endpoints) * runs)
    _JOBS[course_id] = job

    async def _runner():
        try:
            await run_models(course_id, endpoints, runs, job=job,
                             log=lambda msg: _log.info("[Blind-Studie] %s", msg))
            _log.info("[Blind-Studie] %s", job.message)
        except asyncio.CancelledError:
            job.status, job.current = "cancelled", ""
            job.finish()
            job.message = f"Abgebrochen nach {job.done} von {job.total}."
            _log.info("[Blind-Studie] %s", job.message)
        except Exception as e:  # pragma: no cover
            job.status, job.message = "failed", f"Fehler: {e}"
            job.finish()

    job.task = asyncio.get_running_loop().create_task(_runner())
    return job
