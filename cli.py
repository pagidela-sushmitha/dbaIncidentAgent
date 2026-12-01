"""Run a scenario: uv run python cli.py disk_full_inactive_slot."""
from rag import config  # Initialize tracing before framework imports.

import argparse
import json
from time import time_ns

from langchain_core.tracers.langchain import wait_for_all_tracers

from agent.graph import get_incident, resume_incident, start_incident


def main():
    parser = argparse.ArgumentParser(description="Investigate and approve a DBA incident")
    run = parser.add_mutually_exclusive_group(required=True)
    run.add_argument("id", nargs="?", help="Scenario ID for a new incident thread")
    run.add_argument("--resume", metavar="ID", help="Resume an existing incident thread")
    args = parser.parse_args()
    if args.resume is None:
        timestamp = time_ns()
        thread_id = f"{args.id}-{timestamp}"
    else:
        thread_id = args.resume
    print(f"Thread ID: {thread_id}", flush=True)
    try:
        if args.resume is not None:
            try:
                state, waiting = get_incident(thread_id)
            except ValueError as exc:
                parser.error(str(exc))
        else:
            state, waiting = start_incident(args.id, thread_id=thread_id)
        while waiting:
            print(json.dumps(state["plan"], indent=2))
            decisions = {}
            for index, action in enumerate(state["plan"]["actions"]):
                while True:
                    answer = input(f"{index}: {action['action']} on {action['target']} in {action['cluster']} [approve/reject]: ").strip().lower()
                    if answer in {"approve", "reject"}:
                        decisions[str(index)] = answer
                        break
                    print("Enter approve or reject.")
            comment = input("Comment (optional): ")
            state, waiting = resume_incident(thread_id, decisions, comment)
        print(state["report"])
    except (EOFError, KeyboardInterrupt):
        print(f"\nApproval pending. Resume with --resume {thread_id}.")
    finally:
        wait_for_all_tracers()


if __name__ == "__main__":
    main()
