"""Process-wide shutdown state shared by every live submission path."""

import asyncio
import logging
import signal

logger = logging.getLogger("behappy")


class ShutdownGate:
    def __init__(self) -> None:
        self._started = False
        self._reason: str | None = None

    def begin(self, reason: str) -> None:
        if self._started:
            return
        self._started = True
        self._reason = reason
        logger.warning("SHUTDOWN_GATE_CLOSED reason=%s", reason)

    @property
    def started(self) -> bool:
        return self._started

    @property
    def reason(self) -> str | None:
        return self._reason

    def reset_for_tests(self) -> None:
        self._started = False
        self._reason = None


SHUTDOWN_GATE = ShutdownGate()


def chain_shutdown_signals(
    loop: asyncio.AbstractEventLoop, reason_prefix: str = ""
) -> list[str]:
    """Close the gate before delegating to already-installed signal handlers."""
    hooked: list[str] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal_name = sig.name
        try:
            handle = getattr(loop, "_signal_handlers", {}).get(sig)
            if handle is not None:
                callback = handle._callback
                args = handle._args
                if getattr(callback, "_behappy_shutdown_signal_wrapper", False):
                    hooked.append(f"{signal_name}:loop")
                    continue

                def loop_wrapper(
                    *,
                    _callback=callback,
                    _args=args,
                    _reason=f"{reason_prefix}{signal_name}",
                ) -> None:
                    SHUTDOWN_GATE.begin(_reason)
                    _callback(*_args)

                loop_wrapper._behappy_shutdown_signal_wrapper = True  # type: ignore[attr-defined]
                loop.add_signal_handler(sig, loop_wrapper)
                hooked.append(f"{signal_name}:loop")
                continue

            previous = signal.getsignal(sig)
            if callable(previous) and previous is not signal.default_int_handler:
                if getattr(previous, "_behappy_shutdown_signal_wrapper", False):
                    hooked.append(f"{signal_name}:signal")
                    continue

                def signal_wrapper(
                    signum: int,
                    frame: object,
                    *,
                    _previous=previous,
                    _reason=f"{reason_prefix}{signal_name}",
                ) -> None:
                    SHUTDOWN_GATE.begin(_reason)
                    _previous(signum, frame)

                signal_wrapper._behappy_shutdown_signal_wrapper = True  # type: ignore[attr-defined]
                signal.signal(sig, signal_wrapper)
                hooked.append(f"{signal_name}:signal")
            else:
                hooked.append(f"{signal_name}:none")
        except Exception:
            logger.exception("failed to chain shutdown signal %s", signal_name)
            hooked.append(f"{signal_name}:none")
    return hooked
