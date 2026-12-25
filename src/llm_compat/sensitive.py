from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

try:
    import ahocorasick  # type: ignore[import-not-found]

    _HAS_AHOCORASICK = True
except ImportError:
    _HAS_AHOCORASICK = False


class SensitiveDetector:
    def __init__(self, words: list[str]) -> None:
        self._words = [word for word in words if word]
        self._lower_to_words: dict[str, list[str]] = {}
        self._lower_first_index: dict[str, int] = {}
        for index, word in enumerate(self._words):
            key = word.lower()
            bucket = self._lower_to_words.setdefault(key, [])
            if word not in bucket:
                bucket.append(word)
            self._lower_first_index.setdefault(key, index)
        if _HAS_AHOCORASICK and self._words:
            self._automaton = ahocorasick.Automaton()
            for word in self._words:
                self._automaton.add_word(word.lower(), word)
            self._automaton.make_automaton()
        else:
            self._automaton = None

    @property
    def words(self) -> list[str]:
        return list(self._words)

    @property
    def is_available(self) -> bool:
        return len(self._words) > 0

    def contains(self, text: str) -> bool:
        if not text or not self._words:
            return False
        text_lower = text.lower()
        if self._automaton is not None:
            for _ in self._automaton.iter(text_lower):
                return True
            return False
        return any(w.lower() in text_lower for w in self._words)

    def contains_any(self, texts: list[str]) -> bool:
        return any(self.contains(t) for t in texts)

    def detect(self, text: str) -> list[str]:
        if not text or not self._words:
            return []
        text_lower = text.lower()
        if self._automaton is not None:
            matched = {word.lower() for _, word in self._automaton.iter(text_lower)}
            unique: list[str] = []
            for key in sorted(matched, key=self._lower_first_index.__getitem__):
                unique.extend(self._lower_to_words[key])
            return unique
        unique = []
        seen: set[str] = set()
        for word in self._words:
            if word.lower() in text_lower and word not in seen:
                seen.add(word)
                unique.append(word)
        return unique
