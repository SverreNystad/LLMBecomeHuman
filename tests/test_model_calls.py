"""Model calls survive rejected temperatures and provider errors (#111).

The Runner gets a model factory whose backends answer like a real LangChain chat model,
or raise the errors provider SDKs raise; the waits between retries are injected, so no
test waits in real time.
"""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from detroit_benchmark import __main__ as cli
from detroit_benchmark.engine import Runner
from tests.dataset import read_events
from tests.test_benchmark import graph, three_segment_graph


class ProviderError(Exception):
    """An error shaped like the OpenAI and Anthropic SDKs' APIStatusError."""

    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


class BadRequestError(ProviderError):
    def __init__(self, message: str):
        super().__init__(message, 400)


class RateLimitError(ProviderError):
    def __init__(self):
        super().__init__("Error code: 429 - rate limit reached", 429)


class APIConnectionError(Exception):
    """Like openai.APIConnectionError: no status code, only its class name tells."""


def answer(schema, messages):
    prompt = json.loads(messages[1].content)
    if "available_choices" in prompt:
        return schema(
            choice_id=prompt["available_choices"][0]["id"], rationale="It is the first."
        )
    return schema(memory="I remember this chapter.")


class Model:
    """A model factory. Each backend it builds answers the first listed choice, unless
    ``fail`` raises for that call first. It records every temperature it is built with
    and every call made."""

    def __init__(self, fail=lambda temperature, call: None):
        self.fail = fail
        self.temperatures = []
        self.calls = 0

    def __call__(self, provider, model_id, temperature=0, max_tokens=400, api_key=None):
        self.temperatures.append(temperature)

        def invoke(schema, messages):
            self.calls += 1
            self.fail(temperature, self.calls)
            raw = SimpleNamespace(usage_metadata={}, response_metadata={}, id=None)
            return {"raw": raw, "parsed": answer(schema, messages)}

        return SimpleNamespace(
            with_structured_output=lambda schema, **_: SimpleNamespace(
                invoke=lambda messages: invoke(schema, messages)
            )
        )


def rejects_temperature(temperature, call):
    if temperature is not None:
        raise BadRequestError(
            "Error code: 400 - Unsupported value: 'temperature' does not support 0 "
            "with this model. Only the default (1) value is supported."
        )


def experiment(run_dir):
    return json.loads((run_dir / "experiment.json").read_text())


def play(run_dir, model, **options):
    return Runner(graph(), "openai", "gpt-test", run_dir, model_factory=model, **options)


def test_a_model_that_rejects_a_temperature_plays_without_one(tmp_path):
    model = Model(fail=rejects_temperature)
    summary = play(tmp_path / "run", model).run()
    assert summary["status"] == "complete"
    assert experiment(tmp_path / "run")["temperature"] is None
    # Rejected once at 0, then every backend of the Run is built without one.
    assert model.temperatures[0] == 0
    assert set(model.temperatures[1:]) == {None}


def test_a_model_that_accepts_temperature_zero_still_records_it(tmp_path):
    model = Model()
    play(tmp_path / "run", model).run()
    assert experiment(tmp_path / "run")["temperature"] == 0
    assert set(model.temperatures) == {0}


def test_a_resumed_run_keeps_playing_without_the_rejected_temperature(tmp_path):
    def play_three_segments(model, **options):
        story = three_segment_graph()
        return Runner(story, "openai", "gpt-test", tmp_path / "run", model_factory=model, **options)

    first = play_three_segments(Model(fail=rejects_temperature))
    while not first.state["decisions"]:
        first.step()  # Up to the first decision: rejected at 0, answered without one.
    resumed_model = Model(fail=rejects_temperature)
    summary = play_three_segments(resumed_model, resume=True).run()
    assert summary["status"] == "complete"
    assert set(resumed_model.temperatures) == {None}
    assert experiment(tmp_path / "run")["temperature"] is None


def test_an_error_not_about_temperature_still_stops_the_run(tmp_path):
    def bad_request(temperature, call):
        raise BadRequestError("Error code: 400 - invalid schema")

    with pytest.raises(BadRequestError):
        play(tmp_path / "run", Model(fail=bad_request)).run()
    assert experiment(tmp_path / "run")["temperature"] == 0


class Sleep:
    """An injected sleep: records the waits instead of waiting."""

    def __init__(self):
        self.waits = []

    def __call__(self, seconds):
        self.waits.append(seconds)


@pytest.mark.parametrize(
    "error",
    [
        RateLimitError,
        lambda: ProviderError("Error code: 503 - overloaded", 503),
        lambda: APIConnectionError("Connection error."),
    ],
    ids=["429", "5xx", "network"],
)
def test_provider_errors_are_waited_out_and_the_run_continues(tmp_path, error):
    def fails_three_times(temperature, call):
        if call <= 3:
            raise error()

    sleep = Sleep()
    summary = play(tmp_path / "run", Model(fail=fails_three_times), sleep=sleep).run()
    assert summary["status"] == "complete"
    assert sleep.waits == [1, 2, 4]  # Exponential backoff, never waited for real.
    decision = next(e for e in read_events(tmp_path / "run") if e["type"] == "decision")
    assert decision["model_info"]["provider_error_retries"] == 3
    assert experiment(tmp_path / "run")["temperature"] == 0


def always_rate_limited(temperature, call):
    raise RateLimitError()


def test_after_about_ten_minutes_of_provider_errors_the_run_stops_resumably(tmp_path):
    from detroit_benchmark.engine import ProviderUnavailable

    sleep = Sleep()
    run = play(tmp_path / "run", Model(fail=always_rate_limited), sleep=sleep)
    with pytest.raises(ProviderUnavailable, match="last checkpoint"):
        run.run()
    assert 540 <= sum(sleep.waits) <= 660
    assert max(sleep.waits) <= 60
    assert not [e for e in read_events(tmp_path / "run") if e["type"] == "decision"]
    summary = play(tmp_path / "run", Model(), resume=True).run()
    assert summary["status"] == "complete"


def test_broken_replies_keep_their_single_brief_retry(tmp_path):
    long_reply = json.dumps({"choice_id": "inspect", "rationale": "word " * 2000})
    sleep = Sleep()
    run = Runner(
        graph(),
        "mock",
        None,
        tmp_path / "run",
        mock_replies=[long_reply, "not json at all", "{}"],
        sleep=sleep,
    )
    with pytest.raises(RuntimeError, match="after one brief retry"):
        run.run()
    assert run.mock_replies == ["{}"]
    assert sleep.waits == []


@pytest.mark.parametrize(
    "provider,module,cls,no_retries",
    [
        ("openai", "langchain_openai", "ChatOpenAI", 0),
        ("anthropic", "langchain_anthropic", "ChatAnthropic", 0),
        ("deepseek", "langchain_openai", "ChatOpenAI", 0),
        # This client counts attempts, not retries.
        ("google", "langchain_google_genai", "ChatGoogleGenerativeAI", 1),
    ],
)
def test_the_clients_own_retries_are_off_so_the_runner_alone_retries(
    monkeypatch, provider, module, cls, no_retries
):
    from detroit_benchmark.engine import create_model
    from tests.test_benchmark import fake_chat_module

    captured = fake_chat_module(monkeypatch, module, cls)
    create_model(provider, None, 0, api_key="test-only-key")
    assert captured["max_retries"] == no_retries


def play_cli(monkeypatch, run_dir, model, *extra):
    """`play` from the command line, with this model factory and no real waits."""

    def runner(**options):
        return Runner(**options, model_factory=model, sleep=Sleep())

    story = run_dir.parent / "story.json"
    story.write_text(json.dumps(graph()))
    monkeypatch.setattr(cli, "Runner", runner)
    monkeypatch.setattr(
        sys,
        "argv",
        ["detroit-benchmark", "play", str(story), "--provider", "openai",
         "--model", "gpt-test", "--run-dir", str(run_dir), *extra],
    )
    cli.main()


def test_the_cli_says_the_run_can_resume_once_the_provider_keeps_failing(
    tmp_path, monkeypatch, capsys
):
    run_dir = tmp_path / "run"
    with pytest.raises(SystemExit) as stopped:
        play_cli(monkeypatch, run_dir, Model(fail=always_rate_limited))
    assert "--resume" in str(stopped.value.code)
    play_cli(monkeypatch, run_dir, Model(), "--resume")
    assert json.loads((run_dir / "summary.json").read_text())["status"] == "complete"
