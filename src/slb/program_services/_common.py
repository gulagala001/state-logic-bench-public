"""Shared command waves for program service verifiers."""

import threading
from concurrent.futures import ThreadPoolExecutor


def _command_wave(target, actions, *, workers, width, cancel_pending_on_error):
    barrier = threading.Barrier(width)

    def launch(action):
        barrier.wait(timeout=target.ctx.remaining())
        return target.raw(*action)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        if cancel_pending_on_error:
            return list(pool.map(launch, actions))
        futures = [pool.submit(launch, action) for action in actions]
        return [future.result() for future in futures]
