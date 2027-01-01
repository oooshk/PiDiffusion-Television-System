"""ffsubsync, and how sure it is of its answer.

ffsubsync slides the subtitle along the soundtrack and takes the place where
the lines best cover the speech. It always takes one. When the subtitle was right
to begin with, or belongs to another version, that place is only the luckiest of
many: "Patrik, Age 1.5" was in step and was moved 98 seconds. A true match
stands far above everywhere else. This runs ffsubsync unchanged and adds one line
to its log saying how far, for subtitle_sync.believe() to judge.

Run as a program, with ffsubsync's own arguments.
"""

import json
import sys
from typing import Any, Dict, List

import numpy as np

RATE = 100                  # ffsubsync's samples a second
_NEAR = 5 * RATE            # this close to the best place is the same place
_STAY = RATE // 2           # "where it already is", give or take

_seen: List[Dict[str, Any]] = []


def measure(scores: "np.ndarray", sub_len: int, offset: int, score: float) -> Dict[str, Any]:
    """`scores` is the match at every place, minus infinity where it may not go."""
    zero = len(scores) - 1 - sub_len
    best = zero - offset
    allowed = np.isfinite(scores)
    rest = allowed.copy()
    rest[max(0, best - _NEAR):best + _NEAR + 1] = False
    others = scores[rest]
    if len(others) < 2 * _NEAR or not others.std():
        return {"score": float(score), "offset": offset / RATE}
    mean, spread = float(others.mean()), float(others.std())
    here = scores[max(0, zero - _STAY):zero + _STAY + 1]
    here = here[np.isfinite(here)]
    return {"score": float(score), "offset": offset / RATE,
            "sure": round((float(score) - mean) / spread, 2),
            "rival": round((float(others.max()) - mean) / spread, 2),
            "stay": round((float(here.max()) - mean) / spread, 2) if len(here) else None}


def main() -> int:
    from ffsubsync import aligners, ffsubsync
    pick = aligners.FFTAligner._compute_argmax

    def noting(self, convolve, substring):
        pick(self, convolve, substring)
        _seen.append(measure(convolve, len(substring), int(self.best_offset_), float(self.best_score_)))

    aligners.FFTAligner._compute_argmax = noting
    code = ffsubsync.main()
    if _seen:
        print("match:", json.dumps(max(_seen, key=lambda m: m["score"])), file=sys.stderr)
    return code or 0


if __name__ == "__main__":
    sys.exit(main())
