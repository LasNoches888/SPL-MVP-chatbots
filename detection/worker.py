"""Bound admitted work even when an engine ignores a deadline."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import BoundedSemaphore

from detection.ports import AttemptBudget
from detection.signals import Assessment, CheckFailure, FailureCode, TechnicalStatus


TIMEOUT = CheckFailure(TechnicalStatus.TIMEOUT, FailureCode.DETECTOR_TIMEOUT)
UNAVAILABLE = CheckFailure(TechnicalStatus.ERROR, FailureCode.DETECTOR_UNAVAILABLE)
ERROR = CheckFailure(TechnicalStatus.ERROR, FailureCode.DETECTOR_ERROR)


class InferenceWorker:
    def __init__(self, *, workers: int, queued: int):
        if type(workers) is not int or workers < 1 or type(queued) is not int or queued < 0:
            raise ValueError("INVALID_WORKER_LIMITS")
        self._slots = BoundedSemaphore(workers + queued)
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="spl-inference")

    def call(
        self, run: Callable[[], Assessment | CheckFailure], budget: AttemptBudget
    ) -> Assessment | CheckFailure:
        if budget.seconds_remaining() <= 0:
            return TIMEOUT
        if not self._slots.acquire(blocking=False):
            return UNAVAILABLE

        def invoke():
            try:
                return run() if budget.seconds_remaining() > 0 else TIMEOUT
            finally:
                self._slots.release()

        try:
            future = self._executor.submit(invoke)
        except RuntimeError:
            self._slots.release()
            return UNAVAILABLE
        def release_cancelled(completed):
            if completed.cancelled():
                self._slots.release()

        future.add_done_callback(release_cancelled)
        try:
            result = future.result(timeout=budget.seconds_remaining())
        except TimeoutError:
            # A waiting job keeps its slot until dequeued, so expired jobs cannot accumulate.
            return TIMEOUT
        except Exception:
            return ERROR
        return result if budget.seconds_remaining() > 0 else TIMEOUT

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
