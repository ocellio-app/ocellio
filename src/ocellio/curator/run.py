"""CLI: run a curator mechanic on demand.

    python -m ocellio.curator.run consolidation --context dev [--sim 0.92] [--title 0.80]

S3-A is manual-trigger only; write-path / scheduled triggers are a later slice.
Governance default stages every proposal — review them in /proposals.
"""
import argparse
import asyncio

from ocellio.curator.consolidation import run_consolidation
from ocellio.db.pool import make_pool


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ocellio.curator.run", description="Run a curator mechanic")
    p.add_argument("mechanic", choices=["consolidation"])
    p.add_argument("--context", required=True)
    p.add_argument("--sim", type=float, default=0.92,
                   help="embedding cosine similarity threshold (default 0.92)")
    p.add_argument("--title", type=float, default=0.80,
                   help="pg_trgm title similarity threshold (default 0.80)")
    return p


async def _run(args: argparse.Namespace) -> None:
    pool = await make_pool()
    try:
        if args.mechanic == "consolidation":
            props = await run_consolidation(
                pool, context=args.context,
                sim_threshold=args.sim, title_threshold=args.title)
            staged = sum(1 for p in props if p["status"] == "pending")
            applied = sum(1 for p in props if p["status"] == "auto_applied")
            print(f"consolidation[{args.context}]: {len(props)} proposal(s) "
                  f"— {staged} pending, {applied} auto-applied")
    finally:
        await pool.close()


def main() -> None:
    asyncio.run(_run(build_parser().parse_args()))


if __name__ == "__main__":
    main()
