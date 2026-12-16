"""CLI for the knowledge store: backfill summaries, list entries, rebuild hot,
and build the derived vector cache.

    python3 -m miniagent.knowledge backfill --user binzhu
    python3 -m miniagent.knowledge list --user binzhu
    python3 -m miniagent.knowledge rebuild-hot --user binzhu
    python3 -m miniagent.knowledge embed --user binzhu
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ..agent.app import extract_provider_factory, subagent_provider_factory
from ..config import USERS_DATA_ROOT, ConfigError, load_server_config
from .embed import EmbeddingClient
from .service import backfill
from .store import KnowledgeStore
from .vectors import VectorStore


def _store(user: str) -> KnowledgeStore:
    return KnowledgeStore(Path(USERS_DATA_ROOT) / user / "memory" / "knowledge")


def _user_dir(user: str) -> Path:
    path = Path(USERS_DATA_ROOT) / user
    if not path.is_dir():
        raise ConfigError(f"no such user folder: {path}")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m miniagent.knowledge",
        description="Inspect or backfill one user's knowledge memory.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    back = sub.add_parser("backfill", help="distil existing summaries")
    back.add_argument("--user", required=True)
    back.add_argument("--max-entries", type=int, default=5)
    back.add_argument("--provider", default=None)
    back.add_argument("--model", default=None)
    back.add_argument("--base-url", default=None)

    listing = sub.add_parser("list", help="print active knowledge entries")
    listing.add_argument("--user", required=True)

    hot = sub.add_parser("rebuild-hot", help="regenerate hot.md from entries")
    hot.add_argument("--user", required=True)

    embed = sub.add_parser("embed", help="build the vector cache for active entries")
    embed.add_argument("--user", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            entries = _store(args.user).entries()
            for entry in entries:
                meta = f"{entry.get('kind')}/{entry.get('topic')}"
                if entry.get("as_of"):
                    meta += f" as of {entry['as_of']}"
                print(f"[{entry['id']}] ({meta}) {entry['text']}")
            print(f"{len(entries)} active entries")
            return 0
        if args.command == "rebuild-hot":
            lines = _store(args.user).rebuild_hot()
            print("\n".join(lines) if lines else "(hot tier empty)")
            return 0
        if args.command == "backfill":
            user_dir = _user_dir(args.user)
            config = load_server_config()
            if args.provider or args.model or args.base_url:
                chosen = args.provider or config.main_provider or "ollama"
                factory = subagent_provider_factory(
                    provider=chosen, model=args.model, base_url=args.base_url)
            else:
                factory = extract_provider_factory(config)
            stats = backfill(user_dir, args.user, factory(),
                             max_entries=args.max_entries,
                             settings=config.knowledge)
            print(f"files={stats['files']} skipped={stats['skipped']} "
                  f"written={stats['written']} failed={stats['failed']}")
            return 0
        if args.command == "embed":
            config = load_server_config()
            embed_settings = config.knowledge.embed
            if not (embed_settings.enabled and embed_settings.base_url
                    and embed_settings.model):
                raise ConfigError(
                    "knowledge.embed is not enabled with base_url and model")
            store = _store(args.user)
            client = EmbeddingClient(
                embed_settings.base_url, embed_settings.model,
                api_key=embed_settings.api_key)
            vectors = VectorStore(store.root).ensure(store.entries(), client)
            print(f"embedded={len(vectors)} entries")
            return 0
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
