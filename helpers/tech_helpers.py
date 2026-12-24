import math


def whole_tech_cost(cost):
    """Tech costs are whole numbers. Modifier values are stored as decimals,
    so a cost worked out from them is one too (6 + 0.0 = 6.0). A real fraction
    rounds up: with whole points invested, that's when the tech completes
    anyway."""
    return math.ceil(round(cost, 6))
