def band(n):
    """Integer points by size."""
    if n <= 3:
        return 2
    if n <= 8:
        return 5
    if n <= 12:
        return 9
    return 11
