"""Immutable edition data used by the shared resolver."""
from dataclasses import dataclass
from typing import Literal

RulesVersion = Literal["srd-5.1", "srd-5.2.1"]
TestKind = Literal["ability_check", "saving_throw", "attack_roll", "initiative"]


@dataclass(frozen=True)
class Exhaustion:
    disadvantage: tuple[TestKind, ...] = ()
    modifier: int = 0
    speed_divisor: int = 1
    speed_penalty: int = 0
    immobile: bool = False
    hp_divisor: int = 1
    dead: bool = False

    def speed(self, base: int) -> int:
        return 0 if self.immobile else max(0, base // self.speed_divisor - self.speed_penalty)

    def maximum_hp(self, base: int) -> int:
        return base // self.hp_divisor


@dataclass(frozen=True)
class Edition:
    exhaustion: tuple[Exhaustion, ...]  # Cumulative effects, indexed by level 0–6.
    surprise_skips_first_turn: bool
    surprise_disadvantages_initiative: bool
    attribution: str

    def effects(self, level: int) -> Exhaustion:
        if type(level) is not int or not 0 <= level <= 6:
            raise ValueError("Exhaustion level must be an integer from 0 to 6.")
        return self.exhaustion[level]
