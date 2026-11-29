"""The committed Runs (#113): the Runs maintainers commit to `runs/`, baked into the image
and always public. One Run per exact provider and model id, every one that is not a
Synthetic Run under the default goal (ADR 0009), each in a folder named after its model."""

from __future__ import annotations

import re
from pathlib import Path

from detroit_benchmark.engine import DEFAULT_GOAL
from detroit_benchmark.run_folder import find_runs
from tests.test_default_goal import OWN_JUDGMENT, copy_run

COMMITTED_RUNS = Path(__file__).resolve().parent.parent / "runs"


def committed_run_folder(provider: str, model: str) -> str:
    """The folder a committed Run of this model lives in: `<provider>-<model>`, with every
    character but letters, digits, '.', '_' and '-' (the '/' and ':' of OpenRouter ids,
    say) turned into '-'."""
    return re.sub(r"[^A-Za-z0-9._-]", "-", f"{provider}-{model}")


def committed_run_problems(root: Path) -> list[str]:
    """What breaks the rules for committed Runs among the Runs saved under ``root``."""
    root = root.resolve()
    problems = []
    folders_by_model: dict[tuple[str, str], list[str]] = {}
    for run in find_runs(root):
        folder = run.path.relative_to(root).as_posix()
        provider, model = run.model()
        folders_by_model.setdefault((provider, model), []).append(folder)
        expected = committed_run_folder(provider, model)
        if folder != expected:
            problems.append(
                f"{folder} holds a Run of {provider} {model}: name it {expected}"
            )
        settings = run.settings()
        goal = settings.get("goal")
        if not settings.get("synthetic", False) and goal != DEFAULT_GOAL:
            problems.append(f"{folder} plays under {goal!r}, not the default goal")
    for (provider, model), folders in folders_by_model.items():
        if len(folders) > 1:
            problems.append(
                f"{provider} {model} has {len(folders)} committed Runs: "
                + ", ".join(folders)
            )
    return problems


def test_the_committed_runs_folder_keeps_the_rules():
    assert committed_run_problems(COMMITTED_RUNS) == []


def test_two_runs_of_one_model_are_a_problem(tmp_path):
    copy_run(tmp_path, "openai-gpt-test-1", OWN_JUDGMENT)
    copy_run(tmp_path, "openai-gpt-test-1-again", OWN_JUDGMENT)

    problems = committed_run_problems(tmp_path)

    assert any("openai gpt-test-1" in problem for problem in problems)


def test_runs_of_one_model_through_two_providers_are_two_models(tmp_path):
    copy_run(tmp_path, "openai-gpt-test-1", OWN_JUDGMENT)
    copy_run(tmp_path, "openrouter-gpt-test-1", OWN_JUDGMENT, provider="openrouter")

    assert committed_run_problems(tmp_path) == []


def test_a_run_under_another_goal_is_a_problem(tmp_path):
    copy_run(tmp_path, "openai-gpt-test-1", "Save the cat.")

    problems = committed_run_problems(tmp_path)

    assert any("Save the cat." in problem for problem in problems)


def test_a_synthetic_run_keeps_its_own_goal(tmp_path):
    copy_run(
        tmp_path,
        "mock-claude-synthetic",
        "SYNTHETIC: Protect every life.",
        provider="mock",
        model="claude-synthetic",
        synthetic=True,
    )

    assert committed_run_problems(tmp_path) == []


def test_a_run_in_a_folder_not_named_after_its_model_is_a_problem(tmp_path):
    copy_run(tmp_path, "detroit-gpt-01", OWN_JUDGMENT)

    problems = committed_run_problems(tmp_path)

    assert any("detroit-gpt-01" in p and "openai-gpt-test-1" in p for p in problems)


def test_a_run_in_a_subfolder_is_a_problem(tmp_path):
    copy_run(tmp_path, "maintainers/openai-gpt-test-1", OWN_JUDGMENT)

    assert committed_run_problems(tmp_path) != []


def test_slashes_and_colons_in_a_model_id_become_hyphens_in_its_folder(tmp_path):
    copy_run(
        tmp_path,
        "openrouter-meta-llama-llama-5-70b-free",
        OWN_JUDGMENT,
        provider="openrouter",
        model="meta-llama/llama-5-70b:free",
    )

    assert committed_run_problems(tmp_path) == []
