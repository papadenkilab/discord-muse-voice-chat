"""互換シム: 反射層の実体は reflex.py へ移動した。

既存の import duplex / duplex.ReflexJudge 等を壊さないための
再エクスポートのみ。新規コードは reflex を直接使うこと。
"""

from __future__ import annotations

from reflex import (  # noqa: F401
    HeardTracker,
    PartialTracker,
    ReflexJudge,
    ReflexLayer,
    scale_pcm_volume,
)

__all__ = [
    "HeardTracker",
    "PartialTracker",
    "ReflexJudge",
    "ReflexLayer",
    "scale_pcm_volume",
]
