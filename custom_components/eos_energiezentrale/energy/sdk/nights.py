"""What the plant check and the "what if" calculation share about the nights of a house."""
# The months in which a house does not heat with electricity, north and south of the equator.
WARM_MONTHS, SOUTHERN_WARM_MONTHS = (5, 6, 7, 8, 9), (11, 12, 1, 2, 3)
# Next to nothing in a night is a broken sensor or a meter in whole kWh, in W.
LEAST_BASE_W = 20.
