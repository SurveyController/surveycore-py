from __future__ import annotations

import threading
import weakref
from dataclasses import dataclass
from typing import Any, Callable, Dict, Generic, Optional, TypeVar, cast

from surveycore.providers.common import SURVEY_PROVIDER_WJX, normalize_survey_provider

StateT = TypeVar("StateT")


@dataclass
class ProviderRuntimeState:
    pass


class ProviderRuntimeStateStore(Generic[StateT]):
    

    def __init__(self, provider: str, factory: Callable[[], StateT]) -> None:
        self.provider = normalize_survey_provider(provider, default=SURVEY_PROVIDER_WJX)
        self._factory = factory
        self._lock = threading.RLock()
        self._states: Dict[int, tuple[weakref.ref[Any], StateT]] = {}
        self._finalizers: Dict[int, weakref.finalize] = {}
        self._fallback_states: Dict[int, StateT] = {}

    @staticmethod
    def _driver_identity(driver: object) -> int:
        return id(driver)

    @staticmethod
    def _supports_weakref(driver: object) -> bool:
        try:
            weakref.ref(driver)
        except TypeError:
            return False
        return True

    def _cleanup_identity(self, identity: int, ref: weakref.ref[Any]) -> None:
        with self._lock:
            entry = self._states.get(identity)
            if entry is not None and entry[0] is ref:
                self._states.pop(identity, None)
                self._finalizers.pop(identity, None)

    def get_or_create(self, driver: Any) -> StateT:
        if driver is None:
            raise ValueError("driver 不能为空")
        key = cast(object, driver)
        identity = self._driver_identity(key)
        with self._lock:
            if self._supports_weakref(key):
                entry = self._states.get(identity)
                if entry is not None and entry[0]() is key:
                    return entry[1]
                old_finalizer = self._finalizers.pop(identity, None)
                if old_finalizer is not None:
                    old_finalizer.detach()
                state = self._factory()
                ref = weakref.ref(key)
                self._states[identity] = (ref, state)
                self._finalizers[identity] = weakref.finalize(
                    key, self._cleanup_identity, identity, ref
                )
                return state

            existing = self._fallback_states.get(identity)
            if existing is not None:
                return existing
            state = self._factory()
            self._fallback_states[identity] = state
            return state

    def peek(self, driver: Any) -> Optional[StateT]:
        if driver is None:
            return None
        key = cast(object, driver)
        identity = self._driver_identity(key)
        with self._lock:
            if self._supports_weakref(key):
                entry = self._states.get(identity)
                if entry is not None and entry[0]() is key:
                    return entry[1]
                return None
            return self._fallback_states.get(identity)

    def clear(self, driver: Any) -> None:
        if driver is None:
            return
        key = cast(object, driver)
        identity = self._driver_identity(key)
        with self._lock:
            if self._supports_weakref(key):
                entry = self._states.get(identity)
                if entry is not None and entry[0]() is key:
                    self._states.pop(identity, None)
                    finalizer = self._finalizers.pop(identity, None)
                    if finalizer is not None:
                        finalizer.detach()
                return
            self._fallback_states.pop(identity, None)

    def snapshot_size(self) -> int:
        with self._lock:
            stale = [identity for identity, (ref, _state) in self._states.items() if ref() is None]
            for identity in stale:
                self._states.pop(identity, None)
                finalizer = self._finalizers.pop(identity, None)
                if finalizer is not None:
                    finalizer.detach()
            return len(self._states) + len(self._fallback_states)


_STATE_STORES: Dict[str, ProviderRuntimeStateStore[Any]] = {}
_STATE_STORES_LOCK = threading.RLock()


def get_provider_runtime_state_store(
    provider: str,
    factory: Callable[[], StateT],
) -> ProviderRuntimeStateStore[StateT]:
    normalized = normalize_survey_provider(provider, default=SURVEY_PROVIDER_WJX)
    with _STATE_STORES_LOCK:
        existing = _STATE_STORES.get(normalized)
        if existing is None:
            store: ProviderRuntimeStateStore[StateT] = ProviderRuntimeStateStore(normalized, factory)
            _STATE_STORES[normalized] = store
            return store
        return cast(ProviderRuntimeStateStore[StateT], existing)


__all__ = [
    "ProviderRuntimeState",
    "ProviderRuntimeStateStore",
    "get_provider_runtime_state_store",
]
