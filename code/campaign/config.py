"""Local paths and domain errors. No provider configuration is needed."""

from dataclasses import dataclass
from pathlib import Path, PureWindowsPath


class EvidenceError(Exception):
    """Invalid input, missing case or unreadable evidence store."""


class MissingBrief(EvidenceError):
    """A request's campaign has no linked brief."""


@dataclass(frozen=True)
class Config:
    dataset: Path = Path(__file__).resolve().parents[2] / "dataset"

    def __post_init__(self) -> None:
        root = Path(self.dataset).resolve()
        if not root.is_dir():
            raise EvidenceError(f"Dataset directory not found: {root}")
        object.__setattr__(self, "dataset", root)

    def media_file(self, relative: str) -> Path:
        """Resolve an asset only within the supplied media tree."""
        # Reject drive-qualified and network paths before any filesystem lookup.
        reference = PureWindowsPath(relative)
        if (reference.anchor or reference.parts[:1] != ("media",)
                or ".." in reference.parts or ":" in relative):
            raise EvidenceError("Invalid media reference")
        root = (self.dataset / "media").resolve()
        path = (self.dataset / relative).resolve()
        if not root.is_relative_to(self.dataset) or not path.is_relative_to(root):
            raise EvidenceError("Media reference outside the dataset media directory")
        if path.suffix.lower() not in {".jpg", ".mp4"} or not path.is_file():
            raise EvidenceError("Unknown or missing creative asset")
        return path
