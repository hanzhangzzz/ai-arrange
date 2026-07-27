class BriefError(ValueError):
    pass


def validate_brief(brief: dict) -> dict:
    if brief.get("coupling") not in {"low", "medium", "high"}:
        raise BriefError("coupling must be low, medium, or high")
    return brief
