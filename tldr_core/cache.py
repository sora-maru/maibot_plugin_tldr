from collections import OrderedDict
from collections.abc import Callable, Hashable
from time import monotonic
from typing import Generic, TypeVar


Value = TypeVar("Value")


class MemoryCache(Generic[Value]):
    """单进程有界缓存；应为公开摘要与按会话冷却分别创建实例。"""

    def __init__(self, max_entries: int = 256, *, clock: Callable[[], float] = monotonic) -> None:
        if max_entries < 1:
            raise ValueError("缓存容量必须大于零")
        self._max_entries = max_entries
        self._clock = clock
        self._entries: OrderedDict[Hashable, tuple[float, Value]] = OrderedDict()

    def get(self, key: Hashable) -> Value | None:
        if not self._contains_live(key):
            return None
        self._entries.move_to_end(key)
        return self._entries[key][1]

    def put(self, key: Hashable, value: Value, *, ttl_seconds: float) -> None:
        if ttl_seconds <= 0:
            self._entries.pop(key, None)
            return
        self._entries[key] = (self._clock() + ttl_seconds, value)
        self._entries.move_to_end(key)
        if len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def remember_once(self, key: Hashable, value: Value, *, ttl_seconds: float) -> bool:
        if ttl_seconds <= 0:
            return True
        if self._contains_live(key):
            return False
        self.put(key, value, ttl_seconds=ttl_seconds)
        return True

    def clear(self) -> None:
        self._entries.clear()

    def _contains_live(self, key: Hashable) -> bool:
        entry = self._entries.get(key)
        if entry is None:
            return False
        if entry[0] <= self._clock():
            del self._entries[key]
            return False
        return True
