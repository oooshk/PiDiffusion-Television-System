"""PDSN's holding cards, ready made, as PDNN's are.

    python -m branding.pdsn.holding        makes branding/pdsn/ready/news/holding.mkv"""
import sys
from pathlib import Path

from ..pdnn import holding

if __name__ == "__main__":
    holding.main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent / "ready/news/holding.mkv", "pdsn")
