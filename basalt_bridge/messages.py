"""Immutable conversation turns carried by the BASALT_MESSAGES output."""

from dataclasses import dataclass, field

from .integration.images import EncodedImage


@dataclass(frozen=True)
class Message:
    role: str
    text: str = field(repr=False)
    images: tuple[EncodedImage, ...] = field(default=(), repr=False)
