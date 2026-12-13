"""Source interface. A source yields ('raw', key, payload) and ('listing', Listing) events."""
from __future__ import annotations

from typing import Iterator


class Source:
    name = "base"
    # True for sources whose inventory and price are national (Carvana): searched once per
    # model instead of once per market.
    national = False

    def search(self, model_cfg: dict, years: list[int], market: dict) -> Iterator[tuple]:
        raise NotImplementedError

    def close(self) -> None:
        pass
