"""Synthetische Teststudierende mit Abgaben in einen Kurs schreiben (Blind-Grading-Studie).

Legt pro Eintrag der JSON-Datei (falls nötig) einen Teststudierenden an, trägt ihn
als STUDENT in den Kurs ein und speichert die Antwort als ganz normale Abgabe
(Tabelle submissions). Fehlerkategorie und beabsichtigte Punktzahl landen nur in
study_submission_meta und sind für Tutor:innen und Modelle unsichtbar.

Danach im Kurs-Tab „Blind-Bewertung“ → „Aus Kursabgaben übernehmen“ klicken.

JSON-Format (Liste):
  [{"task_title": "Übungsaufgabe 02.1: Eigenschaften von Normen",   # oder "task_id": 1
    "student": "korrekt",            # wird zu Benutzer "test-korrekt"
    "error_type": "korrekt",
    "intended_points": 7,
    "solution": "… Antwort in Markdown/LaTeX …"}, …]

Beispiel (Server vorher stoppen!):
  python scripts/study_seed_submissions.py --course 4 --file docs/numerik-echt-abgaben.json

Zweiter Kurs mit denselben Aufgaben (z. B. für ein zweites Modell parallel),
Aufgaben kopieren und direkt in die Studie übernehmen:
  python scripts/study_seed_submissions.py --course 5 --copy-tasks-from 4 \
      --file docs/numerik-echt-abgaben.json --to-study

Mehrfach ausführbar: eine identische Abgabe desselben Teststudierenden zur selben
Aufgabe wird übersprungen.
"""
import argparse
import json
import unicodedata
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlmodel import Session, select  # noqa: E402

from database.base import create_db_and_tables, engine  # noqa: E402
from database.models import (CourseRole, Course, StudySubmissionMeta, Submission,  # noqa: E402
                             SubmissionStatus, Task, User, UserCourse)
from services.auth_service import hash_password  # noqa: E402

PREFIX = "test-"
COPY_FIELDS = ("title", "task_type", "description", "model_solution", "max_points", "text_template",
               "max_attempts", "hints_enabled", "display_order")


def norm(title: str) -> str:
    return unicodedata.normalize("NFC", str(title or "")).strip()


def copy_tasks(session: Session, src: int, dst: int) -> int:
    """Textaufgaben aus Kurs src nach dst kopieren (gleicher Titel = schon vorhanden)."""
    have = {norm(t.title) for t in session.exec(select(Task).where(Task.course_id == dst)
                                               .where(Task.deleted_at == None)).all()}  # noqa: E711
    n = 0
    for t in session.exec(select(Task).where(Task.course_id == src).where(Task.deleted_at == None)  # noqa: E711
                          .order_by(Task.display_order, Task.id)).all():
        if str(getattr(t.task_type, "value", t.task_type)).lower() != "text" or norm(t.title) in have:
            continue
        data = {f: getattr(t, f) for f in COPY_FIELDS if hasattr(t, f)}
        session.add(Task(course_id=dst, created_by=t.created_by, is_visible=False, **data))
        n += 1
    session.commit()
    return n


def get_student(session: Session, label: str, course_id: int) -> User:
    username = PREFIX + label.strip().lower().replace(" ", "-")
    user = session.exec(select(User).where(User.username == username)).first()
    if not user:
        user = User(username=username, name=f"Test {label}", email=None,
                    password_hash=hash_password(secrets.token_urlsafe(16)))
        session.add(user)
        session.commit()
        session.refresh(user)
    member = session.exec(select(UserCourse).where(UserCourse.user_id == user.id)
                          .where(UserCourse.course_id == course_id)).first()
    if not member:
        session.add(UserCourse(user_id=user.id, course_id=course_id, role_in_course=CourseRole.STUDENT,
                               annotation="Synthetische Testperson (Blind-Studie)"))
        session.commit()
    return user


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--course", type=int, required=True, help="Kurs-ID mit den Aufgaben")
    p.add_argument("--file", required=True, help="JSON-Datei mit den synthetischen Abgaben")
    p.add_argument("--source", default="synthetisch:claude", help="Herkunft (nur Auswertung)")
    p.add_argument("--copy-tasks-from", type=int, default=0,
                   help="Textaufgaben vorher aus diesem Kurs in --course kopieren")
    p.add_argument("--to-study", action="store_true",
                   help="danach alle Abgaben des Kurses in die Blind-Studie übernehmen")
    args = p.parse_args()

    entries = json.loads(Path(args.file).read_text(encoding="utf-8"))
    create_db_and_tables()
    created = skipped = 0
    with Session(engine) as session:
        if not session.get(Course, args.course):
            print(f"Kurs {args.course} gibt es nicht.")
            return 1
        if args.copy_tasks_from:
            print(f"{copy_tasks(session, args.copy_tasks_from, args.course)} Aufgaben aus Kurs "
                  f"{args.copy_tasks_from} kopiert.")
        tasks = session.exec(select(Task).where(Task.course_id == args.course)
                             .where(Task.deleted_at == None)).all()  # noqa: E711
        by_id = {t.id: t for t in tasks}
        by_title = {norm(t.title): t for t in tasks}
        for n, e in enumerate(entries, start=1):
            task = by_id.get(e.get("task_id")) or by_title.get(norm(e.get("task_title", "")))
            if not task:
                print(f"Eintrag {n}: Aufgabe nicht gefunden ({e.get('task_id') or e.get('task_title')!r}).")
                return 1
            intended = e.get("intended_points")
            if intended is not None and not 0 <= float(intended) <= task.max_points:
                print(f"Eintrag {n}: intended_points {intended} liegt nicht zwischen 0 und {task.max_points}.")
                return 1
            student = get_student(session, e["student"], args.course)
            same = session.exec(select(Submission).where(Submission.task_id == task.id)
                                .where(Submission.student_id == student.id)).all()
            if any(s.solution == e["solution"] for s in same):
                skipped += 1
                continue
            sub = Submission(task_id=task.id, student_id=student.id, solution=e["solution"],
                             attempt_number=len(same) + 1, status=SubmissionStatus.PENDING)
            session.add(sub)
            session.commit()
            session.refresh(sub)
            session.add(StudySubmissionMeta(submission_id=sub.id, error_type=e.get("error_type"),
                                            intended_points=intended,
                                            source=e.get("source") or args.source))
            session.commit()
            created += 1
        if args.to_study:
            from services import blind_grading_service as bgs
            rows, _ = bgs.rows_from_course_submissions(session, args.course)
            n, sk = bgs.import_items(session, args.course, rows) if rows else (0, 0)
            print(f"Blind-Studie: {n} Antworten übernommen, {sk} schon vorhanden.")
    print(f"{created} Abgaben angelegt, {skipped} schon vorhanden.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
