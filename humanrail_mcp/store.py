"""Questions, deadlines and the single-answer rule, kept in one SQLite file."""

import hashlib
import json
import os
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

MAX_TITLE = 200
MAX_CONTEXT = 20_000
MAX_CHOICE = 200
MIN_CHOICES, MAX_CHOICES = 2, 10
MIN_TIMEOUT, MAX_TIMEOUT = 10, 604_800
MAX_ANSWER = 10_000
MAX_NAME = 200

_SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (
    id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    context TEXT NOT NULL,
    choices TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    answer TEXT,
    note TEXT,
    answered_by TEXT,
    answered_at REAL
)
"""


class InvalidQuestion(ValueError):
    """The question cannot be asked as given."""


class InvalidAnswer(ValueError):
    """The answer cannot be recorded as given. The question stays open."""


@dataclass(frozen=True)
class Question:
    id: str
    title: str
    context: str
    choices: tuple[str, ...]
    status: str
    created_at: float
    expires_at: float
    answer: str | None
    note: str | None
    answered_by: str | None
    answered_at: float | None


class Store:
    def __init__(self, path: str, clock: Callable[[], float] = time.time):
        self._path = path
        self._clock = clock
        file = Path(path)
        file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Created here, not by SQLite, so it is never readable by other users.
        os.close(os.open(file, os.O_CREAT | os.O_RDWR, 0o600))
        file.chmod(0o600)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self._path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(
        self,
        title: str,
        context: str = "",
        choices: Sequence[str] = (),
        timeout_seconds: int = 3600,
    ) -> tuple[Question, str]:
        """Save a question. Returns it with its link token, which is not kept."""
        title = " ".join(title.split())
        options = [" ".join(choice.split()) for choice in choices]
        _check_question(title, context, options, timeout_seconds)
        question_id = secrets.token_hex(8)
        token = secrets.token_urlsafe(32)
        now = self._clock()
        with self._connect() as db:
            db.execute(
                "INSERT INTO questions (id, token_hash, title, context, choices,"
                " status, created_at, expires_at) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    question_id,
                    _hash(token),
                    title,
                    context,
                    json.dumps(options),
                    now,
                    now + timeout_seconds,
                ),
            )
        question = self.get(question_id)
        assert question is not None
        return question, token

    def get(self, question_id: str) -> Question | None:
        return self._find("SELECT * FROM questions WHERE id = ?", question_id)

    def by_token(self, token: str) -> Question | None:
        return self._find("SELECT * FROM questions WHERE token_hash = ?", _hash(token))

    def answer(self, token: str, answer: str, note: str = "", answered_by: str = "") -> bool:
        """Record the answer. False if the question is unknown or no longer open."""
        question = self.by_token(token)
        if question is None or question.status != "pending":
            return False
        answer, note, answered_by = answer.strip(), note.strip(), answered_by.strip()
        _check_answer(question, answer, note, answered_by)
        # One statement decides the winner, so two people cannot both succeed.
        with self._connect() as db:
            now = self._time_once_locked(db)
            changed = db.execute(
                "UPDATE questions SET status = 'answered', answer = ?, note = ?,"
                " answered_by = ?, answered_at = ?"
                " WHERE token_hash = ? AND status = 'pending' AND expires_at > ?",
                (answer, note or None, answered_by or None, now, _hash(token), now),
            ).rowcount
        return changed == 1

    def cancel(self, question_id: str) -> Question | None:
        """Close an open question. One that is already closed is left as it is."""
        with self._connect() as db:
            now = self._time_once_locked(db)
            db.execute(
                "UPDATE questions SET status = 'cancelled'"
                " WHERE id = ? AND status = 'pending' AND expires_at > ?",
                (question_id, now),
            )
        return self.get(question_id)

    def recent(self, limit: int) -> list[Question]:
        """The latest questions, newest first."""
        return self._select("SELECT * FROM questions ORDER BY created_at DESC LIMIT ?", limit)

    def seconds_left(self, question: Question) -> float:
        return question.expires_at - self._clock()

    def _time_once_locked(self, db: sqlite3.Connection) -> float:
        """The time after any wait for the database, so that wait counts against deadlines."""
        db.execute("BEGIN IMMEDIATE")
        return self._clock()

    def _find(self, query: str, value: str) -> Question | None:
        return next(iter(self._select(query, value)), None)

    def _select(self, query: str, value: str | int) -> list[Question]:
        with self._connect() as db:
            rows = db.execute(query, (value,)).fetchall()
        return [self._question(row) for row in rows]

    def _question(self, row: sqlite3.Row) -> Question:
        fields = {key: row[key] for key in row.keys() if key != "token_hash"}
        fields["choices"] = tuple(json.loads(row["choices"]))
        if row["status"] == "pending" and row["expires_at"] <= self._clock():
            fields["status"] = "expired"
        return Question(**fields)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _check_question(title: str, context: str, choices: list[str], timeout_seconds: int) -> None:
    if not title:
        raise InvalidQuestion("title must not be blank")
    if len(title) > MAX_TITLE:
        raise InvalidQuestion(f"title must be at most {MAX_TITLE} characters; use context for detail")
    if len(context) > MAX_CONTEXT:
        raise InvalidQuestion(f"context must be at most {MAX_CONTEXT} characters")
    if choices and not MIN_CHOICES <= len(choices) <= MAX_CHOICES:
        raise InvalidQuestion(f"give {MIN_CHOICES} to {MAX_CHOICES} choices, or none for a text answer")
    if any(not choice or len(choice) > MAX_CHOICE for choice in choices):
        raise InvalidQuestion(f"each choice must be 1 to {MAX_CHOICE} characters")
    if len(set(choices)) != len(choices):
        raise InvalidQuestion("choices must all be different")
    if not MIN_TIMEOUT <= timeout_seconds <= MAX_TIMEOUT:
        raise InvalidQuestion(f"timeout_seconds must be {MIN_TIMEOUT} to {MAX_TIMEOUT}")


def _check_answer(question: Question, answer: str, note: str, answered_by: str) -> None:
    if question.choices and answer not in question.choices:
        raise InvalidAnswer("Pick one of the choices.")
    if not answer:
        raise InvalidAnswer("Write an answer first.")
    if len(answer) > MAX_ANSWER or len(note) > MAX_ANSWER:
        raise InvalidAnswer(f"Keep it under {MAX_ANSWER} characters.")
    if len(answered_by) > MAX_NAME:
        raise InvalidAnswer(f"Keep the name under {MAX_NAME} characters.")
