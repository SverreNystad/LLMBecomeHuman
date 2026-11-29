"""Two dashboards on one Visitor Run volume (#115): the old and the new pod of a redeploy.

Two app instances on the same runs folder stand in for the two processes. Each has its own
clock, so a heartbeat goes stale without any waiting: an instance whose clock is far ahead
of the one playing a Run sees that Run's heartbeat as stale. A Hold keeps a Run "playing"
at its first model call until the test lets it go. Runs play a tiny made-up story with the
engine's `mock` provider, so a whole Run takes a moment.
"""

from __future__ import annotations

import json
import threading
import time

from fastapi.testclient import TestClient

from detroit_benchmark.dashboard import create_app
from detroit_benchmark.engine import create_model
from tests.test_benchmark import SYNTHETIC_STORY

KEY = "sk-sentinel-handover-7c1f4a"
# Well within the staleness threshold, and well past it.
A_LITTLE_LATER = 5
MUCH_LATER = 10 * 60


class Clock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class Hold:
    """Every Run waits at its first model call until the hold opens; then it plays on, or
    fails at once if the test asked for that."""

    def __init__(self):
        self.open = threading.Event()
        self.waiting = threading.Semaphore(0)
        self.fail = False

    def factory(self, provider, model_id, temperature=0, max_tokens=400, api_key=None):
        self.waiting.release()
        self.open.wait(timeout=30)
        if self.fail:
            raise RuntimeError("let go by the test")
        return create_model("mock", model_id, temperature, max_tokens)

    def let_go(self, fail=False):
        self.fail = fail
        self.open.set()


def instance(tmp_path, hold, clock, **options):
    story = tmp_path / "story.json"
    if not story.exists():
        story.write_text(json.dumps(SYNTHETIC_STORY))
    app = create_app(
        tmp_path / "root",
        allow_own_runs=True,
        model_factory=hold.factory,
        visitor_story=story,
        clock=clock,
        **options,
    )
    return app


def client_of(tmp_path, hold, clock, **options):
    return TestClient(instance(tmp_path, hold, clock, **options))


def start(client, ip="198.51.100.1", model="gpt-test-1"):
    return client.post(
        "/api/visitor-runs",
        json={"provider": "openai", "model": model, "key": KEY},
        headers={"CF-Connecting-IP": ip},
    )


def listed(client, run_id):
    runs = client.get("/api/runs", params={"visitor_runs": [run_id]}).json()["runs"]
    return next(r for r in runs if r["id"] == run_id)


def wait_until_finished(client, run_id, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = listed(client, run_id)
        if run["status"] != "running":
            return run
        time.sleep(0.05)
    raise AssertionError("the Visitor Run did not finish")


def playing_on_first(tmp_path, hold, clock):
    first = client_of(tmp_path, hold, clock)
    response = start(first)
    assert response.status_code == 200, response.text
    run_id = response.json()["id"]
    assert hold.waiting.acquire(timeout=10)
    return first, run_id


def test_a_run_playing_on_the_other_instance_keeps_playing_while_its_heartbeat_is_fresh(
    tmp_path,
):
    hold, clock = Hold(), Clock()
    first, run_id = playing_on_first(tmp_path, hold, clock)

    second = client_of(tmp_path, Hold(), Clock(clock.now + A_LITTLE_LATER))

    assert listed(second, run_id)["status"] == "running"
    hold.let_go()
    assert wait_until_finished(first, run_id)["status"] == "complete"
    assert wait_until_finished(second, run_id)["status"] == "complete"


def test_a_run_whose_heartbeat_is_stale_is_cut_off_when_the_other_instance_starts(
    tmp_path,
):
    hold, clock = Hold(), Clock()
    _, run_id = playing_on_first(tmp_path, hold, clock)

    second = client_of(tmp_path, Hold(), Clock(clock.now + MUCH_LATER))

    run = listed(second, run_id)
    assert run["status"] == "partial"
    assert "restart" in run["stop_reason"]
    hold.let_go(fail=True)


def test_a_run_in_progress_from_before_heartbeats_counts_as_stale(tmp_path):
    folder = tmp_path / "root" / "visitor-runs" / "old-run"
    folder.mkdir(parents=True)
    checkpoint = {"state": {"status": "running", "decisions": []}}
    (folder / "checkpoint.json").write_text(json.dumps(checkpoint))
    (folder / "events.jsonl").write_text("")

    client_of(tmp_path, Hold(), Clock())

    state = json.loads((folder / "checkpoint.json").read_text())["state"]
    assert state["status"] == "partial"
    assert "restart" in state["stop_reason"]


def test_a_run_playing_on_the_other_instance_counts_toward_both_limits(tmp_path):
    hold, clock = Hold(), Clock()
    playing_on_first(tmp_path, hold, clock)  # From 198.51.100.1.
    second = client_of(tmp_path, hold, Clock(clock.now + A_LITTLE_LATER))

    again = start(second, ip="198.51.100.1")
    assert again.status_code == 409
    assert "already" in again.json()["detail"].lower()
    assert start(second, ip="198.51.100.2").status_code == 200
    busy = start(second, ip="198.51.100.3")
    assert busy.status_code == 503
    assert "busy" in busy.json()["detail"].lower()
    hold.let_go(fail=True)


def test_a_stale_run_on_the_other_instance_does_not_count_toward_the_limits(tmp_path):
    hold, clock = Hold(), Clock()
    playing_on_first(tmp_path, hold, clock)
    second = client_of(tmp_path, hold, Clock(clock.now + MUCH_LATER), max_playing=1)

    assert start(second, ip="198.51.100.1").status_code == 200
    hold.let_go(fail=True)


def test_a_draining_instance_refuses_new_runs_and_lets_its_playing_runs_finish(
    tmp_path,
):
    hold = Hold()
    app = instance(tmp_path, hold, Clock(), max_playing=10)
    requests = TestClient(app)
    run_id = start(requests).json()["id"]
    assert hold.waiting.acquire(timeout=10)

    # The server shuts the app down (uvicorn does on SIGTERM): it waits for its Runs.
    served = TestClient(app)
    served.__enter__()
    shutdown = threading.Thread(target=served.__exit__, args=(None, None, None))
    shutdown.start()

    # Runs started before the shutdown began are held too, and let go with the first.
    deadline, n = time.time() + 10, 10
    while (refused := start(requests, ip=f"198.51.100.{n}")).status_code == 200:
        assert time.time() < deadline, "the draining instance kept accepting Runs"
        n += 1
    assert refused.status_code == 503
    assert "updating" in refused.json()["detail"].lower()
    assert "try again in a minute" in refused.json()["detail"].lower()
    assert listed(requests, run_id)["status"] == "running"
    shutdown.join(timeout=1)
    assert shutdown.is_alive(), "the shutdown did not wait for the playing Run"

    hold.let_go()
    shutdown.join(timeout=60)
    assert not shutdown.is_alive()
    assert listed(requests, run_id)["status"] == "complete"


def test_two_runs_of_one_model_finishing_at_once_on_two_instances_give_one_public_run(
    tmp_path,
):
    barrier = threading.Barrier(2, timeout=30)

    class Together(Hold):
        def factory(
            self, provider, model_id, temperature=0, max_tokens=400, api_key=None
        ):
            barrier.wait()
            return create_model("mock", model_id, temperature, max_tokens)

    clock = Clock()
    first = client_of(tmp_path, Together(), clock)
    second = client_of(tmp_path, Together(), clock)
    ids = [
        start(first, ip="203.0.113.1").json()["id"],
        start(second, ip="203.0.113.2").json()["id"],
    ]
    assert wait_until_finished(first, ids[0])["status"] == "complete"
    assert wait_until_finished(second, ids[1])["status"] == "complete"

    for client in (first, second):
        public = [r["id"] for r in client.get("/api/runs").json()["runs"]]
        assert len(public) == 1 and public[0] in ids
