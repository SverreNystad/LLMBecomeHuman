"""python -m detroit_benchmark ..."""

from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path
from .ingest import apply_overrides, compile_from_repo
from .engine import (
    DEFAULT_GOAL,
    DEFAULT_MEMORY_MAX_CHARS,
    DEFAULT_MODELS,
    ProviderUnavailable,
    Runner,
    read_json,
    validate_graph,
)
from .run_folder import RunFolder, canonical_hash


def main():
    p = argparse.ArgumentParser(
        prog="detroit-benchmark", description="LLM narrative-choice benchmark"
    )
    sub = p.add_subparsers(dest="command", required=True)
    ingest = sub.add_parser(
        "ingest", help="Compile local transcript repository (unverified game rules)"
    )
    ingest.add_argument("--repo", type=Path, required=True)
    ingest.add_argument("--out", type=Path, default=Path("story.json"))
    ingest.add_argument("--overrides", type=Path)
    validate = sub.add_parser(
        "validate", help="Verify story graph references and fidelity warnings"
    )
    validate.add_argument("graph", type=Path)
    validate.add_argument("--strict", action="store_true")
    play = sub.add_parser(
        "play", help="Run, log, and checkpoint a complete narrative playthrough"
    )
    play.add_argument(
        "graph",
        type=Path,
        help="Story graph to play; --resume plays on the copy saved in the Run's folder",
    )
    play.add_argument(
        "--provider",
        choices=list(DEFAULT_MODELS),
        required=True,
    )
    play.add_argument("--model")
    play.add_argument("--goal", default=DEFAULT_GOAL)
    play.add_argument("--run-dir", type=Path, required=True)
    play.add_argument(
        "--resume",
        action="store_true",
        help="Continue the Run in --run-dir on the story it started with",
    )
    play.add_argument("--max-steps", type=int, default=30000)
    play.add_argument("--max-prompt-chars", type=int, default=350000)
    play.add_argument(
        "--memory-max-chars",
        type=int,
        default=DEFAULT_MEMORY_MAX_CHARS,
        help="Size limit of each Character Memory, in characters",
    )
    play.add_argument(
        "--temperature",
        type=lambda v: None if v.lower() == "none" else float(v),
        default=0,
        help="Sampling temperature, or 'none' to omit it and use the provider default",
    )
    play.add_argument(
        "--initial-flags", type=Path, help="Optional JSON dict of game-state flags"
    )
    play.add_argument(
        "--hide-relationships",
        action="store_true",
        help="Don't show the game's relationship arrows as Gauge Feedback (shown by default)",
    )
    compare = sub.add_parser("compare", help="Compare saved playthroughs")
    compare.add_argument("run_dirs", type=Path, nargs="+")
    compare.add_argument("--out", type=Path)
    dashboard = sub.add_parser(
        "dashboard", help="Browse saved playthroughs in a local web dashboard"
    )
    dashboard.add_argument("--runs-dir", type=Path, default=Path("runs"))
    dashboard.add_argument(
        "--images-dir",
        type=Path,
        help="Folder with the Synthetic Scene Art and Synthetic Title Art (default: the repository's images/ folder)",
    )
    dashboard.add_argument(
        "--allow-own-runs",
        action="store_true",
        help="Let visitors play Visitor Runs with their own API key (off by default)",
    )
    dashboard.add_argument("--host", default="127.0.0.1")
    dashboard.add_argument("--port", type=int, default=8000)
    args = p.parse_args()
    if args.command == "dashboard":
        import uvicorn
        from .dashboard import create_app

        app = create_app(
            args.runs_dir,
            args.images_dir,
            allow_own_runs=args.allow_own_runs,
        )
        playing = app.state.playing_runs

        class DrainingServer(uvicorn.Server):
            """On SIGTERM (a redeploy) or Ctrl-C the app starts no new Visitor Runs at
            once, and the shutdown waits until those playing have ended. A second
            signal stops waiting. Kubernetes kills the process at the end of its grace
            period whatever is still playing."""

            def handle_exit(self, sig, frame):
                if self.should_exit:
                    playing.abandon()
                else:
                    playing.drain()
                    print(
                        "Shutting down once the Visitor Runs playing have ended"
                        " (press Ctrl-C again to stop them now)"
                    )
                super().handle_exit(sig, frame)

        print(f"Open http://{args.host}:{args.port} to view the benchmark dashboard")
        DrainingServer(
            uvicorn.Config(
                app,
                host=args.host,
                port=args.port,
                # No time limit on the graceful shutdown: the app's own shutdown waits for
                # its Visitor Runs, and the pod's grace period bounds the wait.
                timeout_graceful_shutdown=None,
            )
        ).run()
    elif args.command == "ingest":
        graph = compile_from_repo(args.repo)
        if args.overrides:
            graph = apply_overrides(graph, read_json(args.overrides))
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(graph, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        print(
            json.dumps(
                {
                    "output": str(args.out),
                    "metadata": graph["metadata"],
                    "validation": validate_graph(graph),
                },
                indent=2,
            )
        )
    elif args.command == "validate":
        result = validate_graph(read_json(args.graph), args.strict)
        print(json.dumps(result, indent=2))
        if not result["valid"]:
            raise SystemExit(1)
    elif args.command == "play":
        graph = read_json(args.graph)
        if args.resume:
            saved = RunFolder(args.run_dir).story_graph()
            if saved is not None and canonical_hash(saved) != canonical_hash(graph):
                print(
                    f"Note: {args.graph} has changed since this Run started; "
                    "it plays on the story saved in the Run's folder.",
                    file=sys.stderr,
                )
        run = Runner(
            graph=graph,
            provider=args.provider,
            model_id=args.model,
            run_dir=args.run_dir,
            goal=args.goal,
            # Plays as Visitor Runs do: a condition the story cannot decide takes
            # its default branch.
            allow_unverified=True,
            initial_flags=read_json(args.initial_flags) if args.initial_flags else None,
            max_steps=args.max_steps,
            max_prompt_chars=args.max_prompt_chars,
            memory_max_chars=args.memory_max_chars,
            temperature=args.temperature,
            resume=args.resume,
            show_relationships=not args.hide_relationships,
        )
        try:
            summary = run.run()
        except ProviderUnavailable as exc:
            # The checkpoint is intact: playing again with --resume continues the Run.
            raise SystemExit(
                f"{exc}\nContinue the Run with the same command plus --resume."
            )
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    elif args.command == "compare":
        results = []
        for d in args.run_dirs:
            folder = RunFolder(d)
            summary = folder.summary()
            if summary is None:
                raise SystemExit(f"{d}: the Run has not ended, so it has no summary")
            decisions = {
                e["node_id"]: e.get("decision_key")
                for e in folder.events()
                if e["type"] == "decision"
            }
            results.append(
                {
                    "run_dir": str(d),
                    "provider": summary["provider"],
                    "model": summary["model"],
                    "status": summary["status"],
                    "choices": summary["number_of_choices"],
                    "chapters": len(summary["chapters_visited"]),
                    "fidelity": summary["fidelity"],
                    "decision_map": decisions,
                    "warnings": len(summary["warnings"]),
                }
            )
        keys = set().union(*(r["decision_map"].keys() for r in results))
        disagreements = [
            {
                "node_id": k,
                "selected": {r["run_dir"]: r["decision_map"].get(k) for r in results},
            }
            for k in sorted(keys)
            if len({r["decision_map"].get(k) for r in results}) > 1
        ]
        output = {
            "runs": results,
            "shared_decision_nodes": len(
                set.intersection(*(set(r["decision_map"]) for r in results))
            )
            if results
            else 0,
            "differing_or_unvisited_nodes": disagreements,
            "note": "Different paths may visit different decision nodes. Do not equate coverage with performance.",
        }
        if args.out:
            args.out.write_text(json.dumps(output, indent=2), encoding="utf-8")
        print(json.dumps(output, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
