"""Fetch and parse Wilma school pages with an authenticated session."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
import json
import logging
import re
from html import unescape as _html_unescape
from typing import Any

import aiohttp

from .const import PROBE_PATHS, TIMEZONE
from .models import Child, Course, Exam, Homework, Lesson, LessonNote, NewsItem, SchoolData

_LOGGER = logging.getLogger(__name__)

DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})")
SHORT_DATE_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(?!\d)")
NOTE_HTML_TOKENS = (
    "poissa",
    "myöh",
    "lupa",
    "selvitys",
    "selvittäm",
    "sairas",
    "kehu",
    "kiitos",
    "hyvä",
    "hyve",
    "pitkäjänteisesti",
    "sinnikkäästi",
    "oppimisestasi",
    "toiset huomioon",
    "vastuullisena",
    "digitaalisessa",
    "ympäristöstä",
    "oikeellisuutta",
    "häiritsit",
    "opiskeluvälineitä",
    "tehtäviä tekemättä",
    "käytöksessäsi",
    "et osallistunut",
    "kotitehtävät",
    "tekemättä",
    "tiedoksi",
    "huom",
    "terveys",
    "luvall",
    "aktiiv",
    "tuntimerk",
    "merkintä",
)

DATE_KEYS = ("Date", "date", "Day", "day", "DateTime", "Pvm")
TIME_KEYS = ("Time", "time", "Start", "start", "StartTime", "Hour")
KIND_KEYS = (
    "TypeName",
    "typeName",
    "CodeName",
    "ObservationType",
    "TypeCaption",
    "Caption",
    "caption",
    "Type",
    "type",
    "Name",
    "name",
    "Code",
    "code",
)
TEXT_KEYS = ("Text", "text", "Explanation", "explanation", "Note", "note", "Comment", "comment", "Content", "Remark")
SUBJECT_KEYS = (
    "CourseName",
    "courseName",
    "fullCaption",
    "shortCaption",
    "Subject",
    "subject",
    "Course",
    "course",
    "GroupName",
    "Group",
)
TEACHER_KEYS = ("TeacherName", "teacherName", "Teacher", "teacher")
CODE_KEYS = ("CodeId", "codeId", "Code", "code", "TypeId", "Id")


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%Y-%m-%dT%H:%M:%S", "%d.%m.%Y %H:%M"):
        try:
            return datetime.strptime(text[:19], fmt).date()
        except ValueError:
            continue
    match = DATE_RE.search(text)
    if not match:
        return None
    return parse_date(match.group(1))


def parse_time(value: str | None) -> time | None:
    if not value:
        return None
    text = str(value).strip()
    for fmt in ("%H:%M", "%H.%M", "%H:%M:%S"):
        try:
            return datetime.strptime(text[:8], fmt).time()
        except ValueError:
            continue
    return None


def _abs(base: str, uid: str, path: str) -> str:
    uid = uid.strip("/")
    path = path.strip("/")
    if path.startswith("!"):
        return f"{base.rstrip('/')}/{path}"
    return f"{base.rstrip('/')}/{uid}/{path}"


def _as_text(val: Any) -> str:
    if val is None or val == "":
        return ""
    if isinstance(val, dict):
        return str(
            val.get("Name")
            or val.get("name")
            or val.get("Caption")
            or val.get("caption")
            or val.get("Code")
            or ""
        )
    if isinstance(val, list) and val:
        return _as_text(val[0])
    return str(val).strip()


def _pick(item: dict, keys: tuple[str, ...]) -> str:
    for key in keys:
        if key in item and item[key] not in (None, ""):
            text = _as_text(item[key])
            if text:
                return text
    return ""


def _first_date(item: dict) -> str:
    text = _pick(item, DATE_KEYS)
    if text:
        parsed = parse_date(text)
        return parsed.isoformat() if parsed else text
    for val in item.values():
        if isinstance(val, str) and DATE_RE.search(val):
            parsed = parse_date(val)
            return parsed.isoformat() if parsed else DATE_RE.search(val).group(1)
    return ""


def _note_from_dict(item: dict) -> LessonNote | None:
    date_s = _first_date(item)
    kind = _pick(item, KIND_KEYS)
    text = _pick(item, TEXT_KEYS)
    subject = _pick(item, SUBJECT_KEYS)
    code = _pick(item, CODE_KEYS)
    if not date_s:
        return None
    # Skip timetable slots that only carry a date.
    if not (kind or text or code or subject):
        return None
    if not kind and not text and subject and not any(k in item for k in ("Type", "Code", "Note", "Text", "CodeId")):
        return None
    return LessonNote(
        date=date_s,
        time=_pick(item, TIME_KEYS),
        subject=subject,
        teacher=_pick(item, TEACHER_KEYS),
        kind=kind or code,
        text=text,
        code=code,
    )


def _walk_notes(obj: Any, acc: list[LessonNote], depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(obj, dict):
        note = _note_from_dict(obj)
        if note:
            acc.append(note)
        for key, val in obj.items():
            low = str(key).lower()
            if low in {"schedule", "reservations", "events", "calendar", "lessons"}:
                continue
            _walk_notes(val, acc, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _walk_notes(item, acc, depth + 1)


def _group_info(obj: dict) -> tuple[str, str, str]:
    groups = obj.get("Groups") or obj.get("groups") or []
    if isinstance(groups, dict):
        groups = [groups]
    first = groups[0] if isinstance(groups, list) and groups and isinstance(groups[0], dict) else obj
    subject = (
        _pick(first, SUBJECT_KEYS)
        or _as_text(first.get("ShortCaption") or first.get("shortCaption"))
        or _pick(obj, SUBJECT_KEYS)
    )
    teacher = _pick(first, TEACHER_KEYS) or _pick(obj, TEACHER_KEYS)
    teachers = first.get("Teachers") or first.get("teachers") or obj.get("Teachers")
    if not teacher and isinstance(teachers, list) and teachers:
        teacher = _as_text(teachers[0])
    room = _as_text(first.get("Room") or first.get("room") or obj.get("Room") or obj.get("room"))
    rooms = first.get("Rooms") or first.get("rooms") or obj.get("Rooms")
    if not room and isinstance(rooms, list) and rooms:
        room = _as_text(rooms[0])
    return subject, teacher, room


def _walk_lessons(obj: Any, acc: list[Lesson], depth: int = 0) -> None:
    if depth > 7:
        return
    if isinstance(obj, dict):
        start = _pick(obj, ("Start", "start", "StartTime", "startTime", "Begin", "begin"))
        end = _pick(obj, ("End", "end", "EndTime", "endTime"))
        day_present = any(key in obj for key in ("Day", "day", "WeekDay", "weekday"))
        if start and (end or day_present or obj.get("Groups") or obj.get("groups")):
            subject, teacher, room = _group_info(obj)
            dates = obj.get("dateArray") or obj.get("Dates") or obj.get("dates") or obj.get("DateArray") or []
            if not isinstance(dates, list):
                dates = []
            try:
                day = int(obj.get("Day") or obj.get("day") or obj.get("WeekDay") or 0)
            except (TypeError, ValueError):
                day = 0
            # A weekly slot's Day is the weekday number, not a date.
            date_s = _first_date(obj)
            if not parse_date(date_s):
                date_s = ""
            acc.append(
                Lesson(
                    day=day,
                    date=date_s,
                    start=start,
                    end=end,
                    subject=subject,
                    teacher=teacher,
                    room=room,
                    dates=[str(item) for item in dates],
                )
            )
        for key, val in obj.items():
            if str(key).lower() in {"teachers", "rooms"}:
                continue
            _walk_lessons(val, acc, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _walk_lessons(item, acc, depth + 1)


def _exam_from_dict(item: dict) -> Exam | None:
    date_s = _first_date(item)
    name = _pick(item, ("Name", "name", "Title", "title", "Caption", "caption"))
    subject = _pick(item, SUBJECT_KEYS) or _as_text(item.get("ShortCaption") or item.get("shortCaption"))
    topic = _pick(item, ("Topic", "topic", "Description", "description", "Summary", "summary"))
    grade = _pick(item, ("Grade", "grade", "Mark", "mark"))
    seen = item.get("ExamSeen") not in (None, "")
    teacher = _pick(item, TEACHER_KEYS)
    if not date_s:
        return None
    if not (name or subject or topic or grade):
        return None
    if "Start" in item and "End" in item and not (name or topic or grade):
        return None
    return Exam(
        subject=subject,
        date=date_s,
        name=name,
        grade=grade,
        seen=seen,
        teacher=teacher,
        topic=topic,
    )


def _walk_exams(obj: Any, exams: list[Exam], grades: list[Exam], depth: int = 0) -> None:
    if depth > 6:
        return
    if isinstance(obj, dict):
        exam = _exam_from_dict(obj)
        if exam:
            (grades if exam.grade else exams).append(exam)
        for key, val in obj.items():
            low = str(key).lower()
            if low in {"schedule", "reservations", "rooms", "teachers"}:
                continue
            _walk_exams(val, exams, grades, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _walk_exams(item, exams, grades, depth + 1)
