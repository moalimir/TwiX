"""twix-auditor: visibility + reach-decay checks; trips breakers.

Scaffold entrypoint — run on a timer (2x/day visibility, hourly reach sample).
Run (dev):  python -m services.auditor.main
"""
from __future__ import annotations

import logging

from services.common.db import connect, mode

log = logging.getLogger("twix.auditor")


def run() -> None:
    con = connect()
    try:
        log.info("auditor run — current mode=%s", mode(con))
        # TODO(phase4): visibility check — burner fetches last 2 reply threads;
        #   absent/spam-folded -> trip breaker (system_state=PAUSED).
        # TODO(phase4): reach-decay check — ~1h engagement sample; a run of zero
        #   engagement in active threads -> trip breaker.
        log.warning("scaffold: audits not implemented yet")
    finally:
        con.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    run()
