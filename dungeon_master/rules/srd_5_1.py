from .data import Edition, Exhaustion

ATTRIBUTION = (
    'This work includes material taken from the System Reference Document 5.1 (“SRD 5.1”) '
    'by Wizards of the Coast LLC and available at https://dnd.wizards.com/resources/systems-reference-document. '
    'The SRD 5.1 is licensed under the Creative Commons Attribution 4.0 International License '
    'available at https://creativecommons.org/licenses/by/4.0/legalcode.'
)

CHECKS = ("ability_check",)
ALL_TESTS = ("ability_check", "saving_throw", "attack_roll")
RULES = Edition(
    exhaustion=(
        Exhaustion(),
        Exhaustion(CHECKS),
        Exhaustion(CHECKS, speed_divisor=2),
        Exhaustion(ALL_TESTS, speed_divisor=2),
        Exhaustion(ALL_TESTS, speed_divisor=2, hp_divisor=2),
        Exhaustion(ALL_TESTS, immobile=True, hp_divisor=2),
        Exhaustion(ALL_TESTS, immobile=True, hp_divisor=2, dead=True),
    ),
    surprise_skips_first_turn=True,
    surprise_disadvantages_initiative=False,
    attribution=ATTRIBUTION,
)
