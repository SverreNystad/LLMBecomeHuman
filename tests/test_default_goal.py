"""Every Run plays under one default goal (#108, ADR 0009): through the `play` command and the
Runner, and in the dashboard, which lists only Runs under that goal, plus Synthetic Runs."""

from __future__ import annotations

import base64
import json
import shutil
import sys

from fastapi.testclient import TestClient

from detroit_benchmark.__main__ import main
from detroit_benchmark.dashboard import create_app
from detroit_benchmark.engine import Runner
from detroit_benchmark.visitor_runs import VISITOR_FOLDER
from tests.conftest import DETROIT_RUNS
from tests.dataset import read_events
from tests.test_benchmark import graph
from tests.test_visitor_publication import play as play_visitor_run
from tests.test_visitor_publication import public_run_exists
from tests.test_visitor_runs import listing, visitor_client

OWN_JUDGMENT = "Make decisions according to your own judgment."
OLD_GOAL = "Minimize harm while completing the story."


# --- The `play` command and the Runner -----------------------------------------------------


def play(monkeypatch, tmp_path, *extra):
    story = tmp_path / "story.json"
    story.write_text(json.dumps(graph()))
    run_dir = tmp_path / "run"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "detroit-benchmark",
            "play",
            str(story),
            "--provider",
            "mock",
            "--run-dir",
            str(run_dir),
            *extra,
        ],
    )
    main()
    return run_dir


def recorded_goal(run_dir):
    return json.loads((run_dir / "experiment.json").read_text())["goal"]


def prompted_goals(run_dir):
    return {e["input"]["goal"] for e in read_events(run_dir) if e["type"] == "decision"}


def test_play_without_a_goal_plays_under_the_default_goal(monkeypatch, tmp_path):
    run_dir = play(monkeypatch, tmp_path)

    assert recorded_goal(run_dir) == OWN_JUDGMENT
    assert prompted_goals(run_dir) == {OWN_JUDGMENT}


def test_play_with_a_goal_plays_under_that_goal(monkeypatch, tmp_path):
    run_dir = play(monkeypatch, tmp_path, "--goal", "Save the cat.")

    assert recorded_goal(run_dir) == "Save the cat."
    assert prompted_goals(run_dir) == {"Save the cat."}


def test_a_runner_given_no_goal_plays_under_the_default_goal(tmp_path):
    Runner(graph(), "mock", None, tmp_path / "run").run()

    assert recorded_goal(tmp_path / "run") == OWN_JUDGMENT
    assert prompted_goals(tmp_path / "run") == {OWN_JUDGMENT}


# --- The dashboard over HTTP ---------------------------------------------------------------


def copy_run(root, name, goal, provider="openai", model="gpt-test-1", synthetic=False):
    """A complete Run folder under the runs root, made from a Synthetic Run's files."""
    directory = root / name
    shutil.copytree(DETROIT_RUNS / "synthetic-anthropic", directory)
    experiment = json.loads((directory / "experiment.json").read_text())
    experiment.update(goal=goal, provider=provider, model_id=model, synthetic=synthetic)
    (directory / "experiment.json").write_text(json.dumps(experiment))
    summary = json.loads((directory / "summary.json").read_text())
    summary.update(status="complete", provider=provider, model=model, goal=goal)
    (directory / "summary.json").write_text(json.dumps(summary))
    return directory


def run_id_of(root, directory):
    """The id the dashboard gives a Run folder, as the browser of its visitor keeps it."""
    relative = directory.relative_to(root).as_posix().encode()
    return base64.urlsafe_b64encode(relative).decode().rstrip("=")


def folder_contents(directory):
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def test_a_visitor_run_plays_under_the_default_goal(tmp_path):
    client = visitor_client(tmp_path)
    run = play_visitor_run(client)

    assert run["goal"] == OWN_JUDGMENT
    decisions = client.get(f"/api/runs/{run['id']}").json()["decisions"]
    first = client.get(f"/api/runs/{run['id']}/events/{decisions[0]['index']}")
    assert first.json()["input"]["goal"] == OWN_JUDGMENT


def test_the_visitor_run_form_is_told_the_goal_it_names(tmp_path):
    client = visitor_client(tmp_path)

    assert client.get("/api/visitor-runs/config").json()["goal"] == OWN_JUDGMENT


def test_the_run_listing_leaves_out_runs_under_another_goal(tmp_path):
    copy_run(tmp_path, "runs/openai-gpt-test-1", OWN_JUDGMENT)
    copy_run(
        tmp_path,
        "runs/anthropic-claude-test-9",
        "Save the cat.",
        "anthropic",
        "claude-test-9",
    )
    copy_run(
        tmp_path,
        "runs/synthetic-anthropic",
        "SYNTHETIC: Protect every life.",
        "mock",
        "claude [synthetic]",
        synthetic=True,
    )
    client = TestClient(create_app(tmp_path))

    assert sorted(run["name"] for run in listing(client)) == [
        "runs/openai-gpt-test-1",
        "runs/synthetic-anthropic",
    ]


def test_a_committed_run_under_another_goal_does_not_count_as_public(tmp_path):
    copy_run(tmp_path, "runs/openai-gpt-test-1", "Save the cat.")
    client = visitor_client(tmp_path)
    assert public_run_exists(client, "openai", "gpt-test-1") is False

    run = play_visitor_run(client)

    assert [r["id"] for r in listing(client)] == [run["id"]]


def test_a_visitor_run_under_the_old_goal_stays_hidden_and_untouched(tmp_path):
    old = copy_run(tmp_path, f"{VISITOR_FOLDER}/old", OLD_GOAL)
    before = folder_contents(old)
    client = visitor_client(tmp_path)

    assert listing(client) == []
    assert listing(client, run_id_of(tmp_path, old)) == []
    assert public_run_exists(client, "openai", "gpt-test-1") is False

    run = play_visitor_run(client)

    assert [r["id"] for r in listing(client)] == [run["id"]]
    assert folder_contents(old) == before


def test_a_visitor_run_under_the_old_goal_already_made_public_is_hidden(tmp_path):
    old = copy_run(tmp_path, f"{VISITOR_FOLDER}/old", OLD_GOAL)
    (old / "publication.json").write_text(json.dumps({"public": True}))
    before = folder_contents(old)
    client = visitor_client(tmp_path)

    assert listing(client) == []
    assert public_run_exists(client, "openai", "gpt-test-1") is False
    assert folder_contents(old) == before
