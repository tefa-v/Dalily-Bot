#!/usr/bin/env python3
from datetime import date


class RateLimiter:

    def __init__(self, limit: int = 20):
        self.limit = limit
        self._usage: dict[int, list[str]] = {}

    def allowed(self, user_id: int, limit: int | None = None) -> bool:
        eff = self.limit if limit is None else limit
        if eff == 0:
            return True
        today = date.today().isoformat()
        days = [d for d in self._usage.get(user_id, []) if d == today]
        if len(days) >= eff:
            return False
        days.append(today)
        self._usage[user_id] = days
        return True

    def used_today(self, user_id: int) -> int:
        today = date.today().isoformat()
        return sum(1 for d in self._usage.get(user_id, []) if d == today)


class AnswerCache:

    def __init__(self, max_size: int = 500):
        self._store: dict[str, str] = {}
        self.max_size = max_size

    def get(self, question: str):
        return self._store.get(question)

    def set(self, question: str, answer: str):
        if len(self._store) >= self.max_size:
            self._store.pop(next(iter(self._store)))
        self._store[question] = answer
