"""Deterministic, non-destructive OhMyCaptcha source resolution."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

SourceMode = Literal["bundled", "sibling", "custom", "image"]


class SourceResolutionError(ValueError):
    pass


@dataclass(frozen=True)
class SourceConfig:
    mode: SourceMode = "bundled"
    source_dir: str | None = None
    image: str | None = None
    expected_commit: str | None = None


@dataclass(frozen=True)
class ResolvedSource:
    mode: SourceMode
    build_context: Path | None
    image: str | None
    expected_commit: str | None


class OhMyCaptchaSourceResolver:
    def resolve(self, project_root: Path, config: SourceConfig) -> ResolvedSource:
        root = project_root.expanduser().resolve()
        mode = config.mode
        if mode == "image":
            image = (config.image or "").strip()
            if not image:
                raise SourceResolutionError("image mode requires OMNIBRIDGE_OHMYCAPTCHA_IMAGE")
            return ResolvedSource(mode=mode, build_context=None, image=image, expected_commit=config.expected_commit)
        if mode == "bundled":
            path = root / "sidecars" / "ohmycaptcha"
        elif mode == "sibling":
            path = root.parent / "ohmycaptcha"
        elif mode == "custom":
            raw = (config.source_dir or "").strip()
            if not raw:
                raise SourceResolutionError("custom mode requires OMNIBRIDGE_OHMYCAPTCHA_SOURCE_DIR")
            candidate = Path(raw).expanduser()
            path = candidate if candidate.is_absolute() else root / candidate
        else:
            raise SourceResolutionError(f"unsupported OhMyCaptcha source mode: {mode!r}")
        # Do not clone/reset/mutate here. Setup tooling owns those explicit actions.
        return ResolvedSource(mode=mode, build_context=path.resolve(), image=None, expected_commit=config.expected_commit)


def validate_source(source: ResolvedSource) -> list[str]:
    """Return validation failures without leaking paths outside operator output."""
    if source.mode == "image":
        return []
    path = source.build_context
    if path is None or not path.is_dir():
        return ["source directory does not exist"]
    missing = [name for name in ("LICENSE", "main.py", "src") if not (path / name).exists()]
    return [f"missing required source entry: {name}" for name in missing]
