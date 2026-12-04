from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SyncContext:
    config_root: Path
    home: Path
