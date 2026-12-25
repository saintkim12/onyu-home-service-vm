import hmac
import time

MAX_FAILURES = 5
LOCK_BASE_SECONDS = 900
LOCK_CAP_SECONDS = 86400

OK = "ok"
WRONG = "wrong"
LOCKED = "locked"
NOT_CONFIGURED = "not_configured"


class PinGuard:
    """Server-side PIN check. Counters live in SQLite so restarts do not reset them."""

    def __init__(self, db, pin, clock=time.time):
        self.db = db
        self.pin = pin
        self.clock = clock
        self.db.run("INSERT OR IGNORE INTO pin_state (id) VALUES (1)")

    def _state(self):
        return self.db.one("SELECT failures, lockouts, locked_until FROM pin_state WHERE id = 1")

    def locked_for(self):
        """Seconds left on a lockout, 0 when not locked."""
        with self.db.lock:
            left = self._state()["locked_until"] - self.clock()
        return max(0, int(left + 0.999))

    def verify(self, supplied):
        if not self.pin:
            return NOT_CONFIGURED
        with self.db.lock:
            st = self._state()
            now = self.clock()
            if st["locked_until"] > now:
                return LOCKED
            # Nothing was guessed, so it must not count towards locking everyone out.
            if not supplied:
                return WRONG
            if hmac.compare_digest(supplied.encode("utf-8"), self.pin.encode("utf-8")):
                self.db.run("UPDATE pin_state SET failures=0, lockouts=0 WHERE id=1")
                return OK
            failures = st["failures"] + 1
            lockouts = st["lockouts"]
            locked_until = st["locked_until"]
            if failures >= MAX_FAILURES:
                lockouts += 1
                locked_until = now + min(LOCK_CAP_SECONDS, LOCK_BASE_SECONDS * 2 ** (lockouts - 1))
                failures = 0
            self.db.run(
                "UPDATE pin_state SET failures=?, lockouts=?, locked_until=? WHERE id=1",
                (failures, lockouts, locked_until),
            )
            return WRONG
