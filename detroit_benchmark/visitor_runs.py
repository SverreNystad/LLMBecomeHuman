"""Visitor Runs: a Run a visitor starts from the dashboard with their own API key.

Each one plays in a background thread inside the dashboard process and is saved in its own
folder under the runs root's Visitor Run folder, named with a random, unguessable token.
The key lives only in memory for the life of the Run: it is never written to the run
folder or any log, and error messages are scrubbed of it before they are logged or saved.
See ADR 0003.
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .engine import COMPATIBLE_PROVIDERS, DEFAULT_GOAL, Runner, read_json
from .run_folder import RunFolder, find_runs, read_json_object, write_json_atomic

logger = logging.getLogger(__name__)

# Under the runs root. Its Runs are private: listed only for a request that names their ids.
VISITOR_FOLDER = "visitor-runs"
# The story every Visitor Run plays, permissively, as `play` does.
VISITOR_STORY = Path(__file__).resolve().parents[1] / "data" / "detroit.json"
STOPPED_BY_VISITOR = "Stopped by the visitor"
CUT_OFF = (
    "Cut off by a dashboard restart; it cannot be resumed, because its key is gone"
)
PROVIDERS = (
    "openai",
    "anthropic",
    "google",
    "xai",
    "deepseek",
    "mistral",
    "openrouter",
)

# (provider, key) -> model ids
ModelLister = Callable[[str, str], list[str]]
# The shape of engine.create_model: (provider, model id, temperature, max_tokens=, api_key=).
ModelFactory = Callable[..., object]

_MODEL_LISTS = {
    "openai": "https://api.openai.com/v1/models",
    **{p: f"{base}/models" for p, (base, _) in COMPATIBLE_PROVIDERS.items()},
}


# A provider's model list is read at most this many pages deep.
MAX_MODEL_PAGES = 20


class ProviderAuthError(Exception):
    """The provider rejected the key. The message never contains the key."""


class ProviderUnreachable(Exception):
    """The provider could not be reached, or failed to answer. The message never
    contains the key."""


def list_models(
    provider: str, key: str, client: httpx.Client | None = None
) -> list[str]:
    """The model ids the provider's list-models endpoint returns for this key, sorted.

    Raises :class:`ProviderAuthError` when the provider rejects the key and
    :class:`ProviderUnreachable` when it can't be reached or fails; neither message
    contains the key. ``client`` is for tests (an httpx MockTransport).
    """
    owned = client is None
    client = client or httpx.Client(timeout=20)
    try:
        return sorted(_listed_ids(client, provider, key))
    except httpx.HTTPError as exc:
        reason = scrub(f"{type(exc).__name__}: {exc}", key)
        raise ProviderUnreachable(reason) from None
    finally:
        if owned:
            client.close()


def _provider_get(client: httpx.Client, url: str, key: str, **options) -> dict:
    response = client.get(url, **options)
    if response.status_code in (401, 403) or _google_rejected_key(response):
        raise ProviderAuthError(
            f"The provider rejected the key ({response.status_code})"
        )
    if response.status_code >= 400:
        raise ProviderUnreachable(f"The provider answered {response.status_code}")
    return response.json()


def _google_rejected_key(response: httpx.Response) -> bool:
    """Google answers a bad key with 400 and the reason API_KEY_INVALID."""
    return response.status_code == 400 and (
        "API_KEY_INVALID" in response.text or "API key not valid" in response.text
    )


def _listed_ids(client: httpx.Client, provider: str, key: str) -> list[str]:
    """Every page of the provider's model list."""
    if provider == "anthropic":
        url = "https://api.anthropic.com/v1/models"
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        ids, params = [], {"limit": 1000}
        for _ in range(MAX_MODEL_PAGES):
            body = _provider_get(client, url, key, headers=headers, params=params)
            ids += [m["id"] for m in body.get("data", [])]
            if not (body.get("has_more") and body.get("last_id")):
                break
            params = {"limit": 1000, "after_id": body["last_id"]}
        return ids
    if provider == "google":
        url = "https://generativelanguage.googleapis.com/v1beta/models"
        headers = {"x-goog-api-key": key}
        ids, params = [], {"pageSize": 1000}
        for _ in range(MAX_MODEL_PAGES):
            body = _provider_get(client, url, key, headers=headers, params=params)
            ids += [
                m["name"].removeprefix("models/")
                for m in body.get("models", [])
                # Only models that can chat; embedding models can't play a Run.
                if "generateContent"
                in m.get("supportedGenerationMethods", ["generateContent"])
            ]
            if not body.get("nextPageToken"):
                break
            params = {"pageSize": 1000, "pageToken": body["nextPageToken"]}
        return ids
    headers = {"Authorization": f"Bearer {key}"}
    if provider == "openrouter":
        # OpenRouter lists its models to anyone, so the key is checked on its own.
        _provider_get(client, "https://openrouter.ai/api/v1/key", key, headers=headers)
    body = _provider_get(client, _MODEL_LISTS[provider], key, headers=headers)
    return [m["id"] for m in body.get("data", [])]


def scrub(text: str, key: str) -> str:
    """Text that might echo the key (provider error messages do), with the key removed.

    Providers also echo a key masked, as its first or last few characters ("sk-abc...wxyz"),
    so for a key long enough that they don't give it away, every occurrence of its first 6
    and of its last 4 characters is removed too."""
    if not key:
        return text
    text = text.replace(key, "[key]")
    if len(key) >= 12:
        text = text.replace(key[:6], "[key]").replace(key[-4:], "[key]")
    return text


def start_visitor_run(
    root: Path,
    story: Path,
    provider: str,
    model_id: str,
    key: str,
    model_factory: ModelFactory,
    *,
    stop_requested: threading.Event | None = None,
    on_begin: Callable[[Path], None] | None = None,
    on_end: Callable[[], None] | None = None,
) -> Path:
    """Starts a Visitor Run under the default goal and returns its folder. Its first files
    are written before this returns, so the Run is listed (as playing) straight away.

    ``on_begin`` is called with the Run's folder, made but still empty, before the Run is
    begun in it (the dashboard starts its heartbeat there, so no other process takes it
    for a Run cut off). Setting ``stop_requested`` ends the Run after the model call under
    way; it is kept as a partial Run. A Run that fails is kept as partial too. ``on_end``
    is called once it ends, however (the dashboard then decides whether a complete Run is
    public)."""
    graph = read_json(story)
    directory = root / VISITOR_FOLDER / secrets.token_urlsafe(18)
    directory.mkdir(parents=True)
    if on_begin is not None:
        on_begin(directory)
    runner = Runner(
        graph=graph,
        provider=provider,
        model_id=model_id,
        run_dir=directory,
        goal=DEFAULT_GOAL,
        allow_unverified=True,
        model_factory=model_factory,
        api_key=key,
    )

    def play():
        try:
            while runner.state["status"] == "running":
                if stop_requested is not None and stop_requested.is_set():
                    runner.halt(STOPPED_BY_VISITOR)
                    break
                runner.step()
        except Exception as exc:  # The Run ends partial; the visitor sees why.
            reason = scrub(f"The Run failed: {type(exc).__name__}: {exc}", key)
            logger.warning("Visitor Run %s stopped: %s", directory.name, reason)
            runner.halt(reason)
        finally:
            if on_end is not None:
                on_end()

    threading.Thread(
        target=play, name=f"visitor-run-{directory.name}", daemon=True
    ).start()
    return directory


# --- Publication ----------------------------------------------------------------------------
# The latest complete Run of a model (the same exact provider and model id) is its public
# Run (listed for everyone), unless a committed Run of that model exists: one baked into the
# runs root, outside the Visitor Run folder, which is always public and is never replaced
# by a Visitor Run. So when a Visitor Run completes, it becomes public and the older public
# Visitor Run of its model becomes private again; that one stays on the volume and listed
# for the visitor who started it. "Latest" is by the completion time each Run records in its
# summary. Every decision is taken here, in one place under one lock, and kept in the Run's
# folder in a file written atomically, so it survives restarts. Partial and playing Runs are
# never public and never take part. Decisions are settled at start-up and whenever a Visitor
# Run ends. A Run under any goal but the default one is never listed (ADR 0009), so it never
# takes part and is never public. During a redeploy two dashboard processes share the
# Visitor Run volume, so decisions are also taken under a lock file on the volume.

PUBLICATION_FILE = "publication.json"
PUBLICATION_LOCK_FILE = ".publication.lock"
_publication_lock = threading.Lock()


@contextmanager
def _volume_lock(path: Path) -> Iterator[None]:
    """Holds an exclusive lock on this file, shared with every process that mounts the
    volume. It is the operating system's lock (flock on Linux, msvcrt on Windows), so the
    lock goes with its process if that dies: it is never left stale."""
    with open(path, "a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.02)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def _publication_decision(root: Path) -> Iterator[None]:
    """The locks publication decisions are taken under: this process's, then the volume's.
    Without a Visitor Run folder there is nothing to decide, and no lock file is made."""
    folder = root / VISITOR_FOLDER
    with _publication_lock:
        if not folder.is_dir():
            yield
            return
        with _volume_lock(folder / PUBLICATION_LOCK_FILE):
            yield


def _read_json(path: Path) -> dict:
    return read_json_object(path) or {}


def _model_of(directory: Path) -> tuple[str, str]:
    return RunFolder(directory).model()


def _is_complete(directory: Path) -> bool:
    return RunFolder(directory).is_complete()


def is_listed(directory: Path) -> bool:
    """Whether the dashboard may list this Run: it played under the default goal, or it is
    a Synthetic Run, which keeps its own (ADR 0009). Any other Run is hidden, never public."""
    metadata = RunFolder(directory).metadata()
    return metadata["synthetic"] is True or metadata["goal"] == DEFAULT_GOAL


def is_public(directory: Path) -> bool:
    """Whether this Visitor Run was made public (and is listed at all)."""
    return _read_json(directory / PUBLICATION_FILE).get("public") is True and is_listed(
        directory
    )


def _visitor_runs(root: Path) -> list[Path]:
    folder = root / VISITOR_FOLDER
    if not folder.is_dir():
        return []
    return [p for p in folder.iterdir() if RunFolder(p).is_run()]


def _baked_in_runs(root: Path) -> list[Path]:
    visitors = (root / VISITOR_FOLDER).resolve()
    return [
        folder.path
        for folder in find_runs(root.resolve())
        if not folder.path.is_relative_to(visitors)
    ]


def _completion_order(directory: Path) -> tuple[datetime, str]:
    """When the Run completed, as recorded in its summary; ties (and a Run that recorded
    no time, which sorts first) are broken by folder name, so the order never wavers."""
    completed = RunFolder(directory).metadata()["completed_at"]
    try:
        when = datetime.fromisoformat(completed)
    except (TypeError, ValueError):
        when = datetime.min
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when, directory.name


def _publish(root: Path) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """Decides which Visitor Runs are public, writes each changed decision, and returns the
    models that have a committed Run and the models that have a complete public Run. The
    caller holds the publication locks, this process's and the volume's.

    A model with a committed Run (complete, under the default goal) keeps it as its public
    Run, and none of its Visitor Runs is public. Otherwise its latest complete Visitor Run
    is public, and every older one is private."""
    committed = {
        _model_of(d) for d in _baked_in_runs(root) if _is_complete(d) and is_listed(d)
    }
    complete = [d for d in _visitor_runs(root) if _is_complete(d) and is_listed(d)]
    latest: dict[tuple[str, str], Path] = {}
    for directory in sorted(complete, key=_completion_order):
        latest[_model_of(directory)] = directory
    public_runs = {d for model, d in latest.items() if model not in committed}
    for directory in complete:
        public = directory in public_runs
        decided = _read_json(directory / PUBLICATION_FILE)
        if decided.get("public") is not public:
            write_json_atomic(directory / PUBLICATION_FILE, {"public": public})
    return committed, committed | {_model_of(d) for d in public_runs}


class Publications:
    """Which Visitor Runs under a runs root are public, and which models have a complete
    public Run: a committed Run (baked into the runs root, outside the Visitor Run folder)
    or a Visitor Run made public. :meth:`settle` works it out; the dashboard calls it at
    start-up and whenever a Visitor Run ends, and the answer is kept until the next call,
    so a visitor's request never scans the runs root."""

    def __init__(self, root: Path):
        self.root = root
        self._public: set[tuple[str, str]] = set()
        self._committed: set[tuple[str, str]] = set()

    def settle(self) -> None:
        """Makes the latest complete Visitor Run of each model public, unless a committed
        Run of that model exists, and every other Visitor Run of it private again. Partial
        and playing Runs, and Runs under another goal, never take part."""
        with _publication_decision(self.root):
            self._committed, self._public = _publish(self.root)

    def public_run_exists(self, provider: str, model_id: str) -> bool:
        """Whether a complete public Run of this exact provider and model id exists."""
        with _publication_lock:
            return (provider, model_id) in self._public

    def committed_run_exists(self, provider: str, model_id: str) -> bool:
        """Whether a committed Run of this exact provider and model id exists: then no Visitor
        Run of it is ever public."""
        with _publication_lock:
            return (provider, model_id) in self._committed


# --- Stop and play limits ---------------------------------------------------------------------


class TooManyRequests(Exception):
    """This visitor asked too often within the window."""


class RateLimit:
    """At most ``limit`` requests per visitor (a client IP) in any ``window`` seconds."""

    def __init__(
        self,
        limit: int,
        window: float = 60,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.limit = limit
        self.window = window
        self._clock = clock
        self._seen: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, visitor: str) -> None:
        """Counts a request; raises TooManyRequests when this visitor is over the limit."""
        now = self._clock()
        with self._lock:
            # Forgets visitors whose requests all fall outside the window.
            for other in [
                v for v, t in self._seen.items() if t[-1] <= now - self.window
            ]:
                del self._seen[other]
            seen = self._seen.setdefault(visitor, deque())
            while seen and seen[0] <= now - self.window:
                seen.popleft()
            if len(seen) >= self.limit:
                raise TooManyRequests(
                    "Too many model listings from your address. Wait a minute and try"
                    " again, or type a model id."
                )
            seen.append(now)


class Busy(Exception):
    """The site already plays as many Visitor Runs as it allows."""


class AlreadyPlaying(Exception):
    """This visitor already has a Visitor Run playing."""


class Draining(Exception):
    """This dashboard process is shutting down (a redeploy): it starts no new Visitor Runs."""


# --- Heartbeats and draining ------------------------------------------------------------------
# During a redeploy two dashboard processes share the Visitor Run volume: the new one serves
# the site while the old one drains, finishing the Runs it plays. Each playing Visitor Run
# keeps a heartbeat in its folder, refreshed by the process playing it every
# HEARTBEAT_SECONDS whatever its model calls take. A heartbeat older than
# STALE_HEARTBEAT_SECONDS (three missed beats) means no process plays the Run any more; so
# does a Run with no heartbeat at all (one from before heartbeats). A Run with a fresh
# heartbeat counts as playing in every process: it is listed as playing, it counts toward
# the play limits, and it is never cut off. The heartbeat names its visitor only by a hash
# of their client IP, never by the key, and it is removed when the Run ends.

HEARTBEAT_FILE = "heartbeat.json"
HEARTBEAT_SECONDS = 10.0
STALE_HEARTBEAT_SECONDS = 3 * HEARTBEAT_SECONDS

Clock = Callable[[], float]


def _visitor_tag(visitor: str) -> str:
    """How a heartbeat names its visitor: enough to tell visitors apart, not their IP."""
    return hashlib.sha256(visitor.encode("utf-8")).hexdigest()


def _fresh_heartbeat(directory: Path, clock: Clock) -> dict | None:
    """The Run's heartbeat if it is fresh, else None (stale, or none at all)."""
    path = directory / HEARTBEAT_FILE
    beat = read_json_object(path)
    if beat is None:
        # Missing, or being replaced this instant (Windows refuses to read it for a
        # moment): then the file's own time stands in for the beat it records.
        try:
            beat = {"beat": path.stat().st_mtime}
        except OSError:
            return None
    when = beat.get("beat")
    if not isinstance(when, (int, float)) or clock() - when > STALE_HEARTBEAT_SECONDS:
        return None
    return beat


def _fresh_heartbeats(root: Path, clock: Clock) -> dict[Path, dict]:
    folder = root / VISITOR_FOLDER
    if not folder.is_dir():
        return {}
    beats = {}
    for directory in folder.iterdir():
        if directory.is_dir() and (beat := _fresh_heartbeat(directory, clock)):
            beats[directory] = beat
    return beats


def _remove_heartbeat(directory: Path) -> None:
    try:
        (directory / HEARTBEAT_FILE).unlink(missing_ok=True)
    except OSError:  # Held open by a reader this instant: it goes stale instead.
        pass


class Slot:
    """One playing Visitor Run's place in the limits, and the switch that stops it."""

    def __init__(self, visitor: str):
        self.visitor = visitor
        self.stop_requested = threading.Event()
        self.ended = threading.Event()
        # Set once the Run's folder is made, just before the Run begins in it.
        self.directory: Path | None = None


class PlayingRuns:
    """The Visitor Runs playing under a runs root: those this process plays, and those with
    a fresh heartbeat on the volume, which another dashboard process plays. At most
    ``max_playing`` across the site and ``max_per_visitor`` per visitor (a client IP),
    counting both. A slot frees when its Run ends, however. ``clock`` (seconds) dates the
    heartbeats; tests give each process its own."""

    def __init__(
        self,
        root: Path,
        max_playing: int = 2,
        max_per_visitor: int = 1,
        clock: Clock = time.time,
    ):
        self.root = root
        self.max_playing = max_playing
        self.max_per_visitor = max_per_visitor
        self._clock = clock
        # Tells this process's heartbeats from another's.
        self._process = secrets.token_hex(8)
        self._slots: list[Slot] = []
        self._draining = False
        self._abandoned = False
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)

    def _elsewhere(self) -> list[dict]:
        """The fresh heartbeats of the Runs another process plays."""
        return [
            beat
            for beat in _fresh_heartbeats(self.root, self._clock).values()
            if beat.get("process") != self._process
        ]

    def reserve(self, visitor: str) -> Slot:
        """A slot for a Run about to start; raises Draining, AlreadyPlaying or Busy when
        there is none."""
        with self._lock:
            if self._draining:
                raise Draining("The site is updating; try again in a minute.")
            elsewhere = self._elsewhere()
            tag = _visitor_tag(visitor)
            mine = sum(slot.visitor == visitor for slot in self._slots) + sum(
                beat.get("visitor") == tag for beat in elsewhere
            )
            if mine >= self.max_per_visitor:
                raise AlreadyPlaying(
                    "You already have a Run playing. Stop it or let it finish before"
                    " starting another."
                )
            if len(self._slots) + len(elsewhere) >= self.max_playing:
                raise Busy(
                    "The site is busy: it is already playing as many Visitor Runs as it"
                    " allows. Try again later."
                )
            slot = Slot(visitor)
            self._slots.append(slot)
            return slot

    def begin(self, slot: Slot, directory: Path) -> None:
        """The slot's Run is about to begin in this folder: its heartbeat starts, and beats
        every HEARTBEAT_SECONDS until the slot is released."""
        with self._lock:
            slot.directory = directory
            self._beat(slot)
        threading.Thread(
            target=self._keep_beating,
            args=(slot,),
            name=f"visitor-run-heartbeat-{directory.name}",
            daemon=True,
        ).start()

    def _beat(self, slot: Slot) -> None:
        """Writes the slot's heartbeat. The caller holds the lock."""
        write_json_atomic(
            slot.directory / HEARTBEAT_FILE,
            {
                "beat": self._clock(),
                "process": self._process,
                "visitor": _visitor_tag(slot.visitor),
            },
        )

    def _keep_beating(self, slot: Slot) -> None:
        while not slot.ended.wait(HEARTBEAT_SECONDS):
            with self._lock:
                if slot.ended.is_set():
                    return
                try:
                    self._beat(slot)
                except OSError as exc:  # Tried again at the next beat.
                    logger.warning("A Visitor Run's heartbeat failed: %s", exc)

    def release(self, slot: Slot) -> None:
        with self._lock:
            if slot in self._slots:
                self._slots.remove(slot)
            slot.ended.set()
            if slot.directory is not None:
                _remove_heartbeat(slot.directory)
            self._changed.notify_all()

    def playing_folders(self) -> set[Path]:
        """The folders of the Runs playing: this process's (until their thread has ended
        and their publication is decided), and those with a fresh heartbeat."""
        with self._lock:
            own = {slot.directory for slot in self._slots if slot.directory is not None}
        return own | set(_fresh_heartbeats(self.root, self._clock))

    def stop(self, directory: Path) -> bool:
        """Asks the Run this process plays in this folder to stop; False if it plays no
        such Run."""
        with self._lock:
            slot = next((s for s in self._slots if s.directory == directory), None)
        if slot is None:
            return False
        slot.stop_requested.set()
        return True

    def drain(self) -> None:
        """Starts no more Runs from now on (the process is shutting down); those playing
        play on, and keep beating."""
        with self._lock:
            self._draining = True

    def abandon(self) -> None:
        """Stops waiting for the playing Runs (a second Ctrl-C). They end with the process,
        and the next dashboard to start marks them cut off."""
        with self._lock:
            self._abandoned = True
            self._changed.notify_all()

    def wait_until_ended(self, timeout: float | None = None) -> bool:
        """Waits until no Run plays in this process, or the wait is abandoned; False if
        some still play after ``timeout`` seconds."""
        with self._lock:
            return self._changed.wait_for(
                lambda: self._abandoned or not self._slots, timeout
            )


def mark_cut_off_runs(root: Path, clock: Clock = time.time) -> None:
    """At start-up, a Visitor Run still marked in progress whose heartbeat is stale (or
    missing) was cut off, its process stopped by a redeploy, say, and can never resume, its
    key being gone: it is marked partial. One with a fresh heartbeat plays on in another
    process and is left alone."""
    folder = root / VISITOR_FOLDER
    for directory in folder.iterdir() if folder.is_dir() else []:
        if directory.is_dir() and _fresh_heartbeat(directory, clock) is None:
            RunFolder(directory).stop(CUT_OFF)
            _remove_heartbeat(directory)
