import fcntl
import os


class AlreadyRunning(Exception):
    """Raised when another deep-freeze process already holds the run lock."""


class RunLock:
    """
    Exclusive, non-blocking lock preventing two deep-freeze processes (scheduled
    and/or manual) from running at the same time.

    Backup.prepare_backup() only scopes its cleanup to the client config it is
    about to run, and SQLite only serializes individual statements, not a whole
    Coordinator run - so two overlapping processes backing up the *same* config
    (e.g. a manual run started while a slow scheduled run is still uploading a
    large archive) can still interleave and corrupt each other's staging state.
    Only one process may hold this lock at a time, system-wide.

    Uses flock on an open file descriptor rather than a bare pidfile check: the
    kernel releases the lock automatically when the holding process exits, for
    any reason (including a crash), so there is no stale-lock case to detect or
    clean up - a dead holder's lock is simply gone.
    """

    LOCK_FILE_NAME = "deep-freeze.lock"

    def __init__(self, lock_dir: str):
        self.lock_path = os.path.join(lock_dir, self.LOCK_FILE_NAME)
        self._fh = None

    def __enter__(self):
        # Opened "a+" (not "w"): "w" truncates on open, which would wipe the real
        # holder's PID out from under it if a second, losing process opens the same
        # path while trying (and failing) to acquire the lock.
        self._fh = open(self.lock_path, "a+")
        try:
            fcntl.flock(self._fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            holder = self._read_holder_pid()
            self._fh.close()
            self._fh = None
            holder_desc = f"pid {holder}" if holder else "another process"
            raise AlreadyRunning(
                f"Another deep-freeze run ({holder_desc}) is already using "
                f"{self.lock_path}; not starting a second one.")
        self._fh.seek(0)
        self._fh.truncate()
        self._fh.write(str(os.getpid()))
        self._fh.flush()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._fh is not None:
            fcntl.flock(self._fh, fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None
        return False

    def _read_holder_pid(self):
        try:
            with open(self.lock_path) as f:
                return f.read().strip() or None
        except OSError:
            return None
