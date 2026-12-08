from .data import Edition, Exhaustion

ATTRIBUTION = (
    'This work includes material from the System Reference Document 5.2.1 ("SRD 5.2.1") '
    'by Wizards of the Coast LLC, available at https://www.dndbeyond.com/srd. '
    'The SRD 5.2.1 is licensed under the Creative Commons Attribution 4.0 International License, '
    'available at https://creativecommons.org/licenses/by/4.0/legalcode.'
)

RULES = Edition(
    exhaustion=tuple(Exhaustion(modifier=-2 * level, speed_penalty=5 * level, dead=level == 6)
                     for level in range(7)),
    surprise_skips_first_turn=False,
    surprise_disadvantages_initiative=True,
    attribution=ATTRIBUTION,
)
