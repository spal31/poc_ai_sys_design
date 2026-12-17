"""`python -m prompt_management [--label staging] [--apply]`

Shows (and with `--apply` creates) Langfuse prompt versions for the local defaults.
Credentials come from the Langfuse SDK's `LANGFUSE_*` variables.
"""

import argparse
import sys

from agents.prompts import DEFAULTS, PROMPT_VERSION
from config import PlatformSettings
from observability import build_langfuse_client
from prompt_management.sync import sync_prompts
from prompt_management.types import prompt_name


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="prompt_management")
    parser.add_argument("--label", default="staging", help="label for new versions (never production)")
    parser.add_argument("--apply", action="store_true", help="create versions; default is a dry run")
    args = parser.parse_args(argv)

    settings = PlatformSettings.from_env()
    client = build_langfuse_client(environment=settings.tracing_environment, tracing_enabled=False)
    if client is None:
        print("Langfuse client unavailable: check the LANGFUSE_* variables.", file=sys.stderr)
        return 2
    defaults = {prompt_name(settings.prompt_name_prefix, agent): text for agent, text in DEFAULTS.items()}
    try:
        items = sync_prompts(client, defaults, label=args.label, apply=args.apply)
    except ValueError as err:
        print(str(err), file=sys.stderr)
        return 2
    for item in items:
        verb = ("created" if args.apply else "would create") if item.action == "create" else "unchanged"
        print(f"{verb:13} {item.name}  ({item.reason})")
    print(f"local prompt version {PROMPT_VERSION}; {'applied' if args.apply else 'dry run, nothing written'}")
    client.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
