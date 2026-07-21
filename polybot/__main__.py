import argparse
from pathlib import Path

from .api import PolymarketPublicClient
from .monitor import Settings, ShadowMonitor


parser = argparse.ArgumentParser(description="Polymarket short-crypto MM + complete-set arb shadow monitor")
parser.add_argument("--once", action="store_true", help="run one real-data cycle and exit")
parser.add_argument("--state", default="state/status.json", help="status JSON path")
args = parser.parse_args()

settings = Settings.from_env()
monitor = ShadowMonitor(PolymarketPublicClient(), settings)
monitor.run(Path(args.state), once=args.once)
