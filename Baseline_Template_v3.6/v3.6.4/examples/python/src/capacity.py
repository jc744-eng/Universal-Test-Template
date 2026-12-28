"""Remaining seats in a room, for nonnegative integer counts."""


def remaining(capacity: int, occupied: int) -> int:
    if capacity < 0 or occupied < 0:
        raise ValueError("counts cannot be negative")
    return max(capacity - occupied, 0)
