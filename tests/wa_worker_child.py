"""A real worker process for the process-termination tests
(``tests/test_wa_scenarios/test_s21_graceful_drain.py``).

    python -m tests.wa_worker_child <phone> <ready_file> [turn_seconds]

Runs the real ``Supervisor`` with the real ``InboundDispatcher`` (no arq),
scoped to ``<phone>``, with a turn that writes ``<ready_file>`` when it
starts and then takes ``turn_seconds`` (a slow model call) before it plans
no reply. The stop handlers are the production ones
(``worker_runtime.install_stop_handlers``): SIGTERM on POSIX, SIGBREAK
(``CTRL_BREAK_EVENT``) on Windows. Exits with the supervisor's code.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path


async def _main(phone: str, ready: Path, turn_s: float) -> int:
    from app.models.whatsapp_bot_turn import TurnOutcome
    from app.services.wa_bot.inbound_dispatcher import InboundDispatcher
    from app.services.wa_bot.plan import Plan, TurnRecord
    from app.worker_runtime import Supervisor, install_stop_handlers

    async def slow_turn(claim):
        ready.write_text(str(claim.inbound_id), encoding="utf-8")
        await asyncio.sleep(turn_s)
        return Plan(parts=(), turn=TurnRecord(outcome=TurnOutcome.NO_REPLY, reason="DRAIN_TEST"),
                    conversation=None, tenant_id=None, user_id=None, to_phone=claim.from_phone)

    dispatcher = InboundDispatcher(turn_runner=slow_turn, only_phones=[phone], listen=False,
                                   poll_interval_s=0.1, heartbeat_s=0.5)
    supervisor = Supervisor(dispatchers={"wa-inbound": dispatcher}, arq_factory=None)
    handled = install_stop_handlers(supervisor.request_stop)
    logging.getLogger(__name__).info("child worker ready (signals: %s)", ",".join(handled))
    code = await supervisor.run()
    print(f"turns_done={dispatcher.turns_done} cancelled={dispatcher.cancelled_on_drain}",
          flush=True)
    return code


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    for name in ("sqlalchemy", "sqlalchemy.engine"):
        logging.getLogger(name).setLevel(logging.WARNING)
    phone, ready = argv[0], Path(argv[1])
    turn_s = float(argv[2]) if len(argv) > 2 else 3.0
    return asyncio.run(_main(phone, ready, turn_s))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
