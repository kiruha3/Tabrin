from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .sky_controls import Item


ERROR = "Не удалось подтвердить выбор поля"


def _sequence(value):
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise RuntimeError(ERROR)
    return value


def _runtime(entry):
    runtime = getattr(entry, "runtime", None)
    if not isinstance(runtime, tuple) or any(type(part) is not int for part in runtime):
        raise RuntimeError(ERROR)
    return runtime


def _candidate(entry):
    runtime = _runtime(entry)
    name = getattr(entry, "label", None)
    if (
        not runtime
        or not isinstance(name, str)
        or not name.strip()
        or getattr(entry, "public", None) != name
        or getattr(entry, "role", None) != "textbox"
        or getattr(entry, "date", False)
        or getattr(entry, "state", None) != "empty"
        or getattr(entry, "review", None) is not False
        or getattr(entry, "fingerprint", None) != b""
    ):
        raise RuntimeError(ERROR)
    return runtime, name


@dataclass(frozen=True)
class FieldChoice:
    _candidates: tuple[tuple[tuple[int, ...], str], ...]

    @classmethod
    def from_ids(cls, entries: Sequence[Item], ids: Sequence[int]) -> FieldChoice:
        entries = _sequence(entries)
        ids = _sequence(ids)
        if (
            not 2 <= len(ids) <= 8
            or any(type(index) is not int or not 1 <= index <= len(entries) for index in ids)
            or len(set(ids)) != len(ids)
        ):
            raise RuntimeError(ERROR)
        choice = cls(tuple(_candidate(entries[index - 1]) for index in ids))
        choice._match(entries)
        return choice

    @property
    def choices(self) -> list[dict[str, str | bool]]:
        return [dict(name=name, current=False) for _, name in self._candidates]

    def _match(self, entries: Sequence[Item]) -> dict[tuple[int, ...], tuple[int, Item]]:
        expected = dict(self._candidates)
        if len(expected) != len(self._candidates):
            raise RuntimeError(ERROR)
        matches = {}
        for index, entry in enumerate(_sequence(entries), 1):
            runtime = _runtime(entry)
            if runtime not in expected:
                continue
            if runtime in matches or _candidate(entry) != (runtime, expected[runtime]):
                raise RuntimeError(ERROR)
            matches[runtime] = index, entry
        if matches.keys() != expected.keys():
            raise RuntimeError(ERROR)
        return matches

    def resolve(self, fresh_entries: Sequence[Item], answer: str) -> tuple[int, Item]:
        if not isinstance(answer, str) or not (answer := answer.strip()):
            raise RuntimeError(ERROR)
        if answer.startswith("#") and answer[1:].isdecimal():
            selected = [
                runtime for index, (runtime, _) in enumerate(self._candidates, 1)
                if answer == f"#{index}"
            ]
        else:
            selected = [
                runtime for runtime, name in self._candidates
                if answer.casefold() == name.strip().casefold()
            ]
        if len(selected) != 1:
            raise RuntimeError(ERROR)
        return self._match(fresh_entries)[selected[0]]
