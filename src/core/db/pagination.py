from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Self


def calc_pages(total: int, per_page: int) -> int:
    return (total + per_page - 1) // per_page


@dataclass(frozen=True)
class Page[T]:
    """Страница списка: её номер и размер, всего элементов и страниц."""

    items: tuple[T, ...]
    page: int
    per_page: int
    total: int
    pages: int

    @classmethod
    def from_rows[R](
        cls,
        rows: Sequence[R],
        page: int,
        per_page: int,
        total: int,
        convert: Callable[[R], T],
    ) -> Self:
        """Собирает страницу из её строк и общего числа элементов."""
        return cls(
            items=tuple(convert(row) for row in rows[:per_page]),
            page=page,
            per_page=per_page,
            total=total,
            pages=calc_pages(total, per_page),
        )
