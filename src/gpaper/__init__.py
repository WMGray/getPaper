"""Public package interface for gpaper."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

from .common import Record, Resolution
from .downloader import Downloader
from .resolver import ResolveRow, Resolver

try:
    __version__ = version("gPaper")
except PackageNotFoundError:
    __version__ = "0.1.0"

__all__ = [
    "Downloader",
    "Record",
    "Resolution",
    "ResolveRow",
    "Resolver",
    "__version__",
]
