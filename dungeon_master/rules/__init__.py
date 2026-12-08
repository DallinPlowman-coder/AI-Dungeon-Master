"""Select edition data once when locking a d20 test, then resolve only the saved terms."""
from dataclasses import dataclass
from typing import Literal

from . import srd_5_1, srd_5_2_1
from .data import RulesVersion, TestKind

EDITIONS = {"srd-5.1": srd_5_1.RULES, "srd-5.2.1": srd_5_2_1.RULES}


@dataclass(frozen=True)
class LockedCheck:
    kind: TestKind | None  # None is an unopposed free die.
    target: int | None  # DC for checks and saves, AC for attacks, absent for initiative.
    modifier: int
    mode: Literal["normal", "advantage", "disadvantage"] = "normal"
    skip_first_turn: bool = False

    @property
    def dice_count(self):
        return 1 if self.mode == "normal" else 2

    def resolve(self, faces):
        if len(faces) != self.dice_count or any(type(face) is not int or not 1 <= face <= 20 for face in faces):
            raise ValueError(f"Submit exactly {self.dice_count} d20 face(s), each from 1 to 20.")
        value = min(faces) if self.mode == "disadvantage" else max(faces)
        total = value + self.modifier
        result = {"faces": list(faces), "value": value, "modifier": self.modifier, "total": total}
        if self.kind == "initiative":
            result["first_action_round"] = 2 if self.skip_first_turn else 1
        if self.target is not None:
            succeeded = total >= self.target
            if self.kind == "attack_roll" and value in (1, 20):
                succeeded = value == 20
            result["succeeded"] = succeeded
        return result


def lock_check(version: RulesVersion, kind: TestKind | None, target: int | None, modifier: int, *,
               exhaustion=0, advantage=False, disadvantage=False, surprised=False) -> LockedCheck:
    edition = EDITIONS[version]
    if kind is None:
        if target is not None or advantage or disadvantage or surprised:
            raise ValueError("Choose a test kind for a rules-based roll.")
        return LockedCheck(None, None, modifier)
    if (target is None) != (kind == "initiative"):
        raise ValueError("Supply a DC or AC for a test. Initiative is rolled without a target.")
    if surprised and kind != "initiative":
        raise ValueError("Surprise applies to initiative.")
    effects = edition.effects(exhaustion)
    if effects.dead:
        raise ValueError("A creature at exhaustion level 6 is dead and cannot make a d20 test.")
    ability_kind = "ability_check" if kind == "initiative" else kind
    disadvantage = (disadvantage or ability_kind in effects.disadvantage
                    or (surprised and edition.surprise_disadvantages_initiative))
    mode = "normal"
    if advantage != disadvantage:
        mode = "advantage" if advantage else "disadvantage"
    return LockedCheck(kind, target, modifier + effects.modifier, mode,
                       skip_first_turn=surprised and edition.surprise_skips_first_turn)
