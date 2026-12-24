"""Crear una fila que solo puede existir una vez, aunque dos peticiones lleguen a la par."""

from collections.abc import Callable
from typing import TypeVar

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

Row = TypeVar("Row")


def insert_once(db: Session, row: Row, find: Callable[[], Row | None]) -> Row:
    """Inserta `row`; si otra petición la creó primero, devuelve la existente (`find`) en vez de fallar.

    No confirma la transacción: eso lo decide quien llama.
    """
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
        return row
    except IntegrityError:
        existing = find()
        if existing is None:
            raise
        return existing
