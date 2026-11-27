"""One wording for "days in school" across the parent portal (N-08)."""


def in_school_text(in_school: int, total: int, late: int = 0) -> str:
    """"In school 2 of 2 days · 1 late".

    Late days count as in school, matching the attendance rate. Used by
    the dashboard week card, the concern card, the attendance page and
    the child profile (registered as a Jinja global).
    """
    text = f"In school {in_school} of {total} day{'s' if total != 1 else ''}"
    if late:
        text += f" · {late} late"
    return text
