"""Count the SQL statements a block of code runs, to check a route doesn't run one per row."""

from contextlib import contextmanager
from typing import TYPE_CHECKING

from sqlalchemy import event

if TYPE_CHECKING:
    from collections.abc import Generator

    from sqlalchemy import Engine


@contextmanager
def count_queries(engine: Engine) -> Generator[list[str]]:
    """Collect each statement `engine` runs inside the block into the list it yields."""
    statements: list[str] = []

    def collect(_conn, _cursor, statement, *_args) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", collect)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", collect)
