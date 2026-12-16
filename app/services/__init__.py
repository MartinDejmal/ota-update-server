"""Shared service inputs and the writer boundary for administrative commands."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import Database


@dataclass(frozen=True, slots=True)
class Actor:
    """Trusted audit identity supplied by the authenticated adapter."""

    name: str


@contextmanager
def write_transaction(database: Database) -> Iterator[Session]:
    """Own one writer transaction across a command and its audit records."""
    with database.session() as db, db.begin():
        db.execute(text("BEGIN IMMEDIATE"))
        yield db
