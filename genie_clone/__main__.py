"""Command line for the agent.

    python -m genie_clone build [--scale N]       local DuckDB copy of the gold layer and semantic layer
    python -m genie_clone index                   rebuild the search index, for example nightly
    python -m genie_clone ask "What were total sales last week?"
    python -m genie_clone bench [--fast]          score the benchmark questions
    python -m genie_clone scale catalog           measure how it scales: rows, catalog, values or users
    python -m genie_clone models                  models the provider offers
    python -m genie_clone export                  knowledge added in the app, as YAML for a pull request
    streamlit run genie_clone/app.py              the app
"""
import argparse
import os
import sys

from .settings import Settings


def main() -> int:
    ap = argparse.ArgumentParser(prog="python -m genie_clone", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("--scale", type=int, default=1)
    b.add_argument("--path", default="")
    sub.add_parser("index")
    sub.add_parser("models")
    sub.add_parser("export")
    q = sub.add_parser("ask")
    q.add_argument("question")
    q.add_argument("--fast", action="store_true")
    n = sub.add_parser("bench")
    n.add_argument("--fast", action="store_true")
    n.add_argument("--only", default="")
    n.add_argument("--workers", type=int, default=4)
    n.add_argument("--min", type=float, default=0.0)
    n.add_argument("--out", default="")
    c = sub.add_parser("scale")
    c.add_argument("what", choices=["rows", "catalog", "values", "users"])
    c.add_argument("--size", type=int, default=0, help="copies of the facts, tables, values or users")
    args = ap.parse_args()
    settings = Settings()

    if args.command == "build":
        from .local_build import build
        build(args.path or settings.duckdb_path, args.scale)
        return 0
    if args.command == "bench":
        from .bench import main as bench
        return bench(args)
    if args.command == "scale":
        from .scale import main as scale
        return scale(args)
    if args.command == "models":
        from .llm import open_llm
        print("\n".join(open_llm(settings).models()) or "This provider does not list models.")
        return 0

    from .agent import Agent, Preview, Step
    agent = Agent(settings, rebuild_index=args.command == "index")
    if args.command == "index":
        print(f"Indexed {len(agent.space.objects)} objects into {agent.index.path} ({os.path.getsize(agent.index.path) / 1e6:.1f} MB)")
    elif args.command == "export":
        import yaml
        items = [{"id": k["id"], "question": [k["question"]], "sql": k["body"].splitlines(keepends=True)} for k in agent.store.knowledge() if k["kind"] == "example"]
        text = [{"content": k["body"].splitlines(keepends=True)} for k in agent.store.knowledge() if k["kind"] == "instruction"]
        print(yaml.safe_dump({"example_question_sqls": items, "text_instructions": text}, sort_keys=False, allow_unicode=True))
    else:
        for event in agent.ask(args.question, thorough=not args.fast):
            if isinstance(event, Step):
                print(f"  {event.text}", file=sys.stderr)
            elif not isinstance(event, Preview):
                from .compare import preview
                from .warehouse import Result
                print(f"\n{event.text}\n")
                if event.kind == "data":
                    print(preview(Result(event.columns, [tuple(r) for r in event.rows], event.truncated)))
                    print(f"\n{event.sql}\n\n{'Trusted. ' if event.trusted else ''}Confidence: {event.confidence}. {event.why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
