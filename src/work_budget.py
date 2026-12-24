"""Bounded scheduling for resumable title workers."""
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait


class WorkBudget:
    def __init__(self, deadline, limit):
        self.deadline = deadline
        self.limit = limit
        self.count = 0
        self.stopped = False
        self.lock = threading.Lock()

    def available(self):
        with self.lock:
            return not self.stopped and time.monotonic() < self.deadline and (not self.limit or self.count < self.limit)

    def reserve(self):
        with self.lock:
            if self.stopped or time.monotonic() >= self.deadline or (self.limit and self.count >= self.limit):
                return False
            self.count += 1
            return True

    def stop(self):
        with self.lock:
            self.stopped = True


def process_titles(items, process, budget, workers):
    """Keep only a bounded number of independent title operations in flight."""
    if workers == 1:
        for item in items:
            if not budget.available():
                break
            process(item)
        return
    items = iter(items)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = set()

        def submit_next():
            if budget.available():
                try:
                    item = next(items)
                except StopIteration:
                    return
                pending.add(pool.submit(process, item))

        for _ in range(workers):
            submit_next()
        try:
            while pending:
                completed, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in completed:
                    future.result()
                for _ in completed:
                    submit_next()
        except BaseException:
            budget.stop()
            for future in pending:
                future.cancel()
            raise


