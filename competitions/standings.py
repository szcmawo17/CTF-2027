from .game_services import scoreboard


def ranked_scoreboard(competition):
    """Keep the engine's ordering and share a place between equal totals."""
    rows = scoreboard(competition)
    last_total = None
    for position, row in enumerate(rows, start=1):
        if row["total"] != last_total:
            rank = position
            last_total = row["total"]
        row["rank"] = rank
    return rows
