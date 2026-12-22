"""Print log of the bridge: which order has already been printed in which revision.

Two cases in which the server delivers a ticket a second time:
- printed, but the acknowledgement got lost (network gone): after the lease
  the same ticket comes again;
- "Nochmal senden" on the tablet while the first attempt got through after all.
The kitchen should not get a second slip then, and never an older state after
a newer one (docs/04 §confirm, contract b).

Only order ids and revisions are stored, no names or numbers.
"""

import json
import os
from pathlib import Path

KEEP = 2000


class PrintedLog:
    def __init__(self, path: Path, keep: int = KEEP):
        self.path = path
        self.keep = keep
        self._printed: dict[str, int] = {}
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                self._printed = {
                    str(k): int(v) for k, v in data.get("printed", {}).items()
                }
            except (OSError, ValueError, AttributeError):
                # Broken file: better to print twice once than never.
                self._printed = {}

    def already(self, order_id: str, revision: int) -> bool:
        """True if this or a newer revision has already been printed."""
        return self._printed.get(order_id, -1) >= revision

    def record(self, order_id: str, revision: int) -> None:
        self._printed.pop(order_id, None)  # to the end: the oldest drop out first
        self._printed[order_id] = revision
        while len(self._printed) > self.keep:
            self._printed.pop(next(iter(self._printed)))
        self._save()

    def _save(self) -> None:
        # Write first, then replace: a power cut in the middle leaves the old file intact.
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps({"printed": self._printed}), encoding="utf-8")
        os.replace(tmp, self.path)
