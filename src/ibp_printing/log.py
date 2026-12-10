"""Verbose, structured logging for printer troubleshooting, and an error log.

Two files are written side by side in the log directory, one pair per
application so separate processes never share (and fight over rotating) a file:

* ``printer-<app>.log``   - human-readable lines, ``key=value`` data appended.
* ``printer-<app>.jsonl`` - one JSON object per line, for grepping or loading later.

Every record carries the host name, process ID, thread name, and the current
print attempt ID (if any), so one failed label can be followed end to end.

:func:`configure_error_log` adds a third file, ``errors-<app>.jsonl``: every
WARNING and above from the whole application (not just this package), in the
same JSON format. The stations' log uploads copy it to ``ibp-server`` with the
printer logs.
"""

import contextlib
import contextvars
import datetime
import importlib.metadata
import json
import logging
import os
import re
import socket
import sys
import tempfile
import threading
import time
import uuid
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

LOGGER_NAME = "ibp_printing"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 20
ERROR_LOG_MAX_BYTES = 5 * 1024 * 1024
ERROR_LOG_BACKUP_COUNT = 4
HOSTNAME = socket.gethostname()
DEFAULT_APP = "ibp-printing"
_APP_NAME_PATTERN = re.compile(r"[^A-Za-z0-9_.-]+")

_ATTEMPT_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "ibp_printing_attempt_id", default=None
)
# Set by quiet(): routine records are dropped, errors still get through.
_QUIET: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "ibp_printing_quiet", default=False
)
_CONFIGURED_DIRS: set[tuple[Path, str]] = set()
_CONFIGURE_LOCK = threading.Lock()


def get_logger(name: str) -> logging.Logger:
    """Return a logger under the package namespace."""
    if name == LOGGER_NAME or name.startswith(LOGGER_NAME + "."):
        return logging.getLogger(name)
    return logging.getLogger(f"{LOGGER_NAME}.{name}")


def log_event(logger: logging.Logger, level: int, message: str, /, **data: Any) -> None:
    """Log ``message`` with structured ``data`` attached.

    The first three parameters are positional-only, so ``data`` may itself
    contain keys named ``logger``, ``level`` or ``message``.
    """
    if level < logging.ERROR and _QUIET.get():
        return
    logger.log(level, message, extra={"data": data}, stacklevel=2)


@contextlib.contextmanager
def quiet() -> Iterator[None]:
    """Drop this package's records below ERROR logged inside the block.

    For status polls (an app re-running ``discover()`` every few seconds):
    every pass would otherwise log the whole discovery, burying the history
    of real print attempts as the log rotates. The caller should log changes
    itself (printer appeared / disappeared). The flag is per thread and per
    context, so a print running elsewhere is still logged in full.
    """
    token = _QUIET.set(True)
    try:
        yield
    finally:
        _QUIET.reset(token)


def current_attempt_id() -> Optional[str]:
    """Return the active print attempt ID, if one is set."""
    return _ATTEMPT_ID.get()


@contextlib.contextmanager
def attempt(label: str, **data: Any) -> Iterator[str]:
    """Tag every record logged inside the block with an attempt ID.

    A fresh ID is minted for the outermost block. A nested block (for example
    ``print_image`` called by the label watcher's per-file attempt) reuses the
    active ID, so one ID covers the whole story, including the spooler job name.
    """
    outer_id = _ATTEMPT_ID.get()
    attempt_id = outer_id or uuid.uuid4().hex[:10]
    token = _ATTEMPT_ID.set(attempt_id)
    logger = get_logger("attempt")
    started = time.monotonic()
    if outer_id is not None:
        data = {**data, "nested": True}
    log_event(logger, logging.INFO, f"BEGIN {label}", **data)
    try:
        yield attempt_id
    except BaseException as exc:
        log_event(
            logger,
            logging.ERROR,
            f"END {label} (raised {type(exc).__name__})",
            elapsed_s=round(time.monotonic() - started, 3),
        )
        raise
    else:
        log_event(
            logger,
            logging.INFO,
            f"END {label}",
            elapsed_s=round(time.monotonic() - started, 3),
        )
    finally:
        _ATTEMPT_ID.reset(token)


@contextlib.contextmanager
def timed_step(logger: logging.Logger, step: str, **data: Any) -> Iterator[None]:
    """Log how long a step took, and log loudly if it raised."""
    started = time.monotonic()
    log_event(logger, logging.DEBUG, f"step {step} ...", **data)
    try:
        yield
    except BaseException as exc:
        log_event(
            logger,
            logging.ERROR,
            f"step {step} FAILED",
            elapsed_s=round(time.monotonic() - started, 3),
            error=describe_exception(exc),
        )
        raise
    log_event(
        logger,
        logging.DEBUG,
        f"step {step} ok",
        elapsed_s=round(time.monotonic() - started, 3),
    )


_EXCEPTION_ATTRS = (
    # pywintypes.error and com_error.
    "winerror",
    "funcname",
    "strerror",
    "hresult",
    "excepinfo",
    # wmi.x_wmi (and its subclasses) wrap the underlying com_error.
    "info",
    "com_error",
)


def describe_exception(exc: BaseException) -> dict[str, Any]:
    """Extract the useful fields from an exception, including pywin32/WMI errors."""
    details: dict[str, Any] = {"type": type(exc).__name__, "repr": repr(exc)}
    try:
        text = str(exc)
    except Exception:  # pylint: disable=broad-exception-caught
        text = ""
    if text:
        details["str"] = text
    for attr in _EXCEPTION_ATTRS:
        try:
            value = getattr(exc, attr, None)
        except Exception:  # pylint: disable=broad-exception-caught
            continue
        if value is None or value == "":
            continue
        details[attr] = value if isinstance(value, (int, str)) else repr(value)
    return details


def exception_summary(exc: BaseException) -> str:
    """One line for an error list: ``Type: text (winerror=..., ...)``."""
    details = describe_exception(exc)
    head = f"{details['type']}: {details.get('str') or details['repr']}"
    extras = [
        f"{key}={details[key]}"
        for key in _EXCEPTION_ATTRS
        if key in details and str(details[key]) not in head
    ]
    return f"{head} ({', '.join(extras)})" if extras else head


def add_context(record: logging.LogRecord) -> bool:
    """Handler filter: attach host, attempt ID, and a data dict to every record."""
    record.host = HOSTNAME
    record.attempt_id = _ATTEMPT_ID.get() or "-"
    if not isinstance(getattr(record, "data", None), dict):
        record.data = {}
    return True


class HumanFormatter(logging.Formatter):
    """``time level [attempt] logger: message | key=value ...``"""

    def __init__(self) -> None:
        super().__init__(
            "%(asctime)s %(levelname)-7s [%(attempt_id)s] %(threadName)s "
            "%(name)s: %(message)s"
        )

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        data = getattr(record, "data", None)
        if data:
            pairs = " ".join(f"{key}={_compact(value)}" for key, value in data.items())
            text = f"{text} | {pairs}"
        return text


def _timestamp(record: logging.LogRecord) -> str:
    """Local time with its UTC offset: ``2026-11-26T14:03:12.481-06:00``."""
    moment = datetime.datetime.fromtimestamp(record.created).astimezone()
    return moment.isoformat(timespec="milliseconds")


class JsonFormatter(logging.Formatter):
    """One JSON object per record.

    ``app`` and ``version`` name the program writing the file; each is left
    out of the record when not given.
    """

    def __init__(self, app: Optional[str] = None, version: Optional[str] = None):
        super().__init__()
        self.app = app
        self.version = version

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {"ts": _timestamp(record), "level": record.levelname}
        if self.app:
            payload["app"] = self.app
        if self.version:
            payload["version"] = self.version
        payload |= {
            "logger": record.name,
            "host": getattr(record, "host", HOSTNAME),
            "pid": record.process,
            "thread": record.threadName,
            "attempt_id": getattr(record, "attempt_id", "-"),
            "msg": record.getMessage(),
        }
        data = getattr(record, "data", None)
        if data:
            payload["data"] = data
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=repr, ensure_ascii=False)


def _compact(value: Any) -> str:
    if isinstance(value, str):
        return value if value and " " not in value else json.dumps(value)
    return json.dumps(value, default=repr, ensure_ascii=False)


class SafeRotatingFileHandler(RotatingFileHandler):
    """A size-rotating file handler whose rotation can fail without loss.

    Two processes of the same app (say, two shippy windows, or ``shippy
    diagnose-printer`` next to a running shippy) can still hold one log file
    open. On Windows the second process's open handle makes renaming the file
    fail with a sharing violation. The standard handler then drops the record
    being written, and because it shifts the backups *before* renaming the
    current file, every failed attempt pushes the history one slot further
    and deletes the oldest backup.

    This handler instead:

    * renames the current file out of the way first, so the usual failure (the
      file is open elsewhere) happens before any backup is touched;
    * undoes every rename it made if a later step fails, and only deletes the
      oldest backup once the whole rotation has succeeded;
    * on failure reopens the current file in append mode and keeps writing,
      notes the failure in the log itself, and does not try to rotate again
      for ``retry_interval_s`` (so a busy log is not renamed on every record).

    A record it cannot write because of the file itself (an ``OSError``: the
    file is open elsewhere, the disk is full) is dropped quietly, where the
    standard handler prints a traceback to stderr for every such record; the
    next record tries the file again.

    A custom ``namer``/``rotator`` is not supported; backups are plain renames.
    """

    retry_interval_s = 300.0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._retry_after = 0.0
        self.clock = time.monotonic
        self.last_rotation_error: Optional[BaseException] = None

    def shouldRollover(self, record: logging.LogRecord) -> int:
        if self.clock() < self._retry_after:
            return False
        return super().shouldRollover(record)

    def handleError(self, record: logging.LogRecord) -> None:
        if isinstance(sys.exc_info()[1], OSError):
            return
        super().handleError(record)

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None  # type: ignore[assignment]
        try:
            if self.backupCount > 0:
                self._rotate_files()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.last_rotation_error = exc
            self._retry_after = self.clock() + self.retry_interval_s
            self.stream = self._open()  # mode "a": keep appending
            self._note_rotation_failure(exc)
            return
        self.last_rotation_error = None
        self._retry_after = 0.0
        if not self.delay:
            self.stream = self._open()

    def _rotate_files(self) -> None:
        """Shift ``base`` -> ``.1`` -> ... -> ``.N``, all or nothing."""
        base = self.baseFilename
        backups = [f"{base}.{index}" for index in range(1, self.backupCount + 1)]
        stamp = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        holding = f"{base}.rotating-{stamp}"
        dropping = f"{backups[-1]}.dropping-{stamp}"
        done: list[tuple[str, str]] = []
        try:
            if os.path.exists(base):
                os.rename(base, holding)
                done.append((base, holding))
            if os.path.exists(backups[-1]):
                os.rename(backups[-1], dropping)
                done.append((backups[-1], dropping))
            for index in range(len(backups) - 1, 0, -1):
                source, target = backups[index - 1], backups[index]
                if os.path.exists(source):
                    os.rename(source, target)
                    done.append((source, target))
            if os.path.exists(holding):
                os.rename(holding, backups[0])
                done.append((holding, backups[0]))
        except OSError:
            for source, target in reversed(done):
                with contextlib.suppress(OSError):
                    os.rename(target, source)
            raise
        if os.path.exists(dropping):
            with contextlib.suppress(OSError):
                os.remove(dropping)

    def _note_rotation_failure(self, exc: BaseException) -> None:
        """Write a WARNING line about ``exc`` straight into this file."""
        record = logging.LogRecord(
            f"{LOGGER_NAME}.log",
            logging.WARNING,
            __file__,
            0,
            "log rotation failed (is another copy of this app running?); "
            "still appending to the current file, retrying in %d s",
            (int(self.retry_interval_s),),
            None,
        )
        record.data = {
            "file": self.baseFilename,
            "error": describe_exception(exc),
        }
        add_context(record)
        if self.stream is None:
            return
        with contextlib.suppress(Exception):
            self.stream.write(self.format(record) + self.terminator)
            self.flush()


def default_log_dir() -> Path:
    """Per-machine log directory (``%LOCALAPPDATA%\\ibp-printing\\logs`` on Windows)."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        return Path(base) / "ibp-printing" / "logs"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "ibp-printing" / "logs"


def _safe_app_name(app: str) -> str:
    return _APP_NAME_PATTERN.sub("-", app).strip("-.") or DEFAULT_APP


def log_file_names(app: str = DEFAULT_APP) -> tuple[str, str]:
    """The ``(text, json)`` log file names used for ``app``."""
    safe = _safe_app_name(app)
    return f"printer-{safe}.log", f"printer-{safe}.jsonl"


def error_log_file_name(app: str = DEFAULT_APP) -> str:
    """The error log's file name for ``app``: ``errors-<app>.jsonl``."""
    return f"errors-{_safe_app_name(app)}.jsonl"


def _open_file_handler(
    path: Path, *, max_bytes: int, backup_count: int
) -> tuple[SafeRotatingFileHandler, Optional[OSError]]:
    """A rotating handler for ``path``, and why it could not be opened yet.

    Another process can hold a log file open for a moment: on the Windows
    laptops the log upload copies this folder at sign-in, just as the label
    watcher starts. That must not stop the application, so the handler then
    opens the file with the first record it can write.
    """
    try:
        handler = SafeRotatingFileHandler(
            path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
        )
        return handler, None
    except OSError as exc:
        handler = SafeRotatingFileHandler(
            path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
            delay=True,
        )
        return handler, exc


def _warn_busy_log_files(busy: list[tuple[str, OSError]]) -> None:
    """One WARNING per log file that could not be opened at startup."""
    for name, exc in busy:
        log_event(
            logging.getLogger(LOGGER_NAME),
            logging.WARNING,
            "log file could not be opened; it opens with the first record it can",
            file=name,
            error=describe_exception(exc),
        )


def _add_file_handlers(
    target: logging.Logger, log_dir: Path, formatters: dict[str, logging.Formatter]
) -> list[tuple[str, OSError]]:
    """Add a rotating handler per file name; return the files that were busy."""
    busy: list[tuple[str, OSError]] = []
    for filename, formatter in formatters.items():
        handler, error = _open_file_handler(
            log_dir / filename,
            max_bytes=LOG_MAX_BYTES,
            backup_count=LOG_BACKUP_COUNT,
        )
        if error is not None:
            busy.append((filename, error))
        handler.setFormatter(formatter)
        handler.addFilter(add_context)
        target.addHandler(handler)
    return busy


def configure_logging(
    log_dir: Optional[Path] = None,
    *,
    app: str = DEFAULT_APP,
    version: Optional[str] = None,
    console: bool = True,
    level: int = logging.DEBUG,
) -> Path:
    """Attach the text and JSON file handlers to the package logger.

    Each application writes its own pair of files, ``printer-<app>.log`` and
    ``printer-<app>.jsonl`` (shippy uses ``app="shippy"``, the label watcher
    ``app="watcher"``, ``ibp-print-diag`` ``app="diag"``). Separate processes
    must never share a rotating file: on Windows one process's open handle
    stops another from rotating it. Two copies of the *same* app can still
    share a file; ``SafeRotatingFileHandler`` then keeps appending and retries
    rotation later instead of losing records or backups.

    ``version`` (the host application's) goes into every JSON record.

    Safe to call more than once; handlers are only added the first time for a
    given directory and app. Records still propagate to the root logger, so a
    host application's own log file also receives them.

    A file that cannot be opened (another process has it open) never raises:
    it is opened with the first record it can take, and a WARNING says so.

    Returns:
        The directory logs are written to.
    """
    log_dir = Path(log_dir) if log_dir else default_log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    text_name, json_name = log_file_names(app)

    package_logger = logging.getLogger(LOGGER_NAME)
    package_logger.setLevel(level)

    with _CONFIGURE_LOCK:
        if (log_dir, text_name) in _CONFIGURED_DIRS:
            return log_dir
        _CONFIGURED_DIRS.add((log_dir, text_name))

        busy = _add_file_handlers(
            package_logger,
            log_dir,
            {
                text_name: HumanFormatter(),
                json_name: JsonFormatter(app=app, version=version),
            },
        )

        # pythonw.exe has no stderr; a StreamHandler would fail on every record.
        has_console = any(
            isinstance(existing, logging.StreamHandler)
            and not hasattr(existing, "baseFilename")
            for existing in package_logger.handlers
        )
        if console and sys.stderr is not None and not has_console:
            stream = logging.StreamHandler()
            stream.setLevel(logging.INFO)
            stream.setFormatter(HumanFormatter())
            stream.addFilter(add_context)
            package_logger.addHandler(stream)

    _warn_busy_log_files(busy)
    log_event(
        package_logger,
        logging.INFO,
        "logging configured",
        log_dir=str(log_dir),
        app=app,
        version=version,
        files=[text_name, json_name],
        python=sys.version.split()[0],
        executable=sys.executable,
        platform=sys.platform,
        pid=os.getpid(),
    )
    for hook in list(_CONFIGURE_HOOKS):
        try:
            hook(f"configure_logging(app={app})")
        except Exception:  # pylint: disable=broad-exception-caught
            package_logger.exception("configure_logging hook failed")
    return log_dir


def configure_error_log(
    app: str,
    *,
    version: Optional[str] = None,
    log_dir: Optional[Path] = None,
    level: int = logging.WARNING,
) -> Path:
    """Write the whole application's warnings and errors to ``errors-<app>.jsonl``.

    Adds one handler to the **root** logger, so it receives records from
    every logger in the process (the application's own, this package's,
    libraries'), at ``level`` and above, in the :class:`JsonFormatter` format
    with ``app`` and ``version`` set. The file sits in the same directory as
    the printer logs (default :func:`default_log_dir`), which the stations'
    log uploads copy to ``ibp-server``. It rotates at 5 MB and keeps 4 backups.

    Only the handler filters by level: the root logger's own level is left
    alone. Call :func:`install_exception_hooks` as well, so uncaught
    exceptions are logged.

    Safe to call more than once; the handler is only added the first time for
    a given directory and app. As in :func:`configure_logging`, a file that
    cannot be opened never raises.

    Returns:
        The directory the error log is written to.
    """
    log_dir = Path(log_dir) if log_dir else default_log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    name = error_log_file_name(app)
    with _CONFIGURE_LOCK:
        if (log_dir, name) in _CONFIGURED_DIRS:
            return log_dir
        _CONFIGURED_DIRS.add((log_dir, name))
        handler, error = _open_file_handler(
            log_dir / name,
            max_bytes=ERROR_LOG_MAX_BYTES,
            backup_count=ERROR_LOG_BACKUP_COUNT,
        )
        handler.setLevel(level)
        handler.setFormatter(JsonFormatter(app=app, version=version))
        handler.addFilter(add_context)
        logging.getLogger().addHandler(handler)
    if error is not None:
        _warn_busy_log_files([(name, error)])
    return log_dir


# Called with a context string at the end of every configure_logging call,
# e.g. to record which printing mode (direct USB on/off) is active.
_CONFIGURE_HOOKS: list[Callable[[str], Any]] = []


def add_configure_hook(hook: Callable[[str], Any]) -> None:
    """Run ``hook(context)`` after each :func:`configure_logging` (once per hook)."""
    if hook not in _CONFIGURE_HOOKS:
        _CONFIGURE_HOOKS.append(hook)


def package_version() -> str:
    """The installed ibp-printing version, or ``"unknown"``."""
    try:
        return importlib.metadata.version("ibp-printing")
    except Exception:  # pylint: disable=broad-exception-caught
        return "unknown"


def install_exception_hooks() -> None:
    """Route uncaught exceptions (main and worker threads) into the log."""
    logger = get_logger("uncaught")

    def _sys_hook(exc_type, exc, tb):
        logger.critical("uncaught exception", exc_info=(exc_type, exc, tb))

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        thread_name = args.thread.name if args.thread else "?"
        if args.exc_value is None:
            logger.critical(
                "uncaught %s in thread %s", args.exc_type.__name__, thread_name
            )
            return
        logger.critical(
            "uncaught exception in thread %s",
            thread_name,
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook
