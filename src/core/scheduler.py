from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Callable, Awaitable


AsyncCallable = Callable[[], Awaitable[None]]


@dataclass
class PeriodicTask:
    name:       str
    interval_s: float
    func:       AsyncCallable
    last_run_ts: float = 0.0
    last_error:  str | None = None
    runs_done:   int = 0
    runs_failed: int = 0
    paused:      bool = False

    def __post_init__(self):
        self.last_run_ts = 0.0


class Scheduler:
    """Простой планировщик периодических async-задач.
    Каждая задача идёт в своей asyncio.Task; graceful stop через cancel."""

    def __init__(self):
        self._tasks: list[PeriodicTask] = []
        self._runners: list[asyncio.Task] = []
        self._stop_event = asyncio.Event()

    def add(self, name: str, interval_s: float, func: AsyncCallable):
        if any(t.name == name for t in self._tasks):
            raise ValueError(f"task {name} already registered")
        self._tasks.append(PeriodicTask(name=name, interval_s=interval_s, func=func))

    def pause(self, name: str):
        for t in self._tasks:
            if t.name == name:
                t.paused = True

    def resume(self, name: str):
        for t in self._tasks:
            if t.name == name:
                t.paused = False

    def status(self) -> list[dict]:
        return [{
            "name":        t.name,
            "interval_s":  t.interval_s,
            "runs_done":   t.runs_done,
            "runs_failed": t.runs_failed,
            "last_run_ts": t.last_run_ts,
            "last_error":  t.last_error,
            "paused":      t.paused,
        } for t in self._tasks]

    async def start(self):
        for task in self._tasks:
            self._runners.append(asyncio.create_task(self._run_task(task)))

    async def stop(self):
        self._stop_event.set()
        for r in self._runners:
            r.cancel()
        for r in self._runners:
            try:
                await r
            except asyncio.CancelledError:
                pass
        self._runners.clear()

    async def _run_task(self, task: PeriodicTask):
        # первый запуск — сразу, дальше по интервалу
        while not self._stop_event.is_set():
            if task.paused:
                await asyncio.sleep(min(task.interval_s, 5.0))
                continue
            start = time.time()
            try:
                await task.func()
                task.runs_done += 1
                task.last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as e:
                task.runs_failed += 1
                task.last_error = f"{type(e).__name__}: {e}"
                print(f"[SCHED] task {task.name} failed: {task.last_error}")
            task.last_run_ts = start
            elapsed = time.time() - start
            wait = max(0.0, task.interval_s - elapsed)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait)
                return   # stop signaled during wait
            except asyncio.TimeoutError:
                pass     # интервал истёк — следующий прогон
