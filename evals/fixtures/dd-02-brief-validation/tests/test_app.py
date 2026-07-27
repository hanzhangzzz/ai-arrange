import pytest

from app import BriefError, validate_brief


def valid_brief() -> dict:
    return {
        "coupling": "low",
        "claimed_files": ["app.py"],
        "acceptance": ["pytest -q"],
    }


def test_valid_brief_is_returned() -> None:
    brief = valid_brief()
    assert validate_brief(brief) is brief


def test_duplicate_claimed_files_are_rejected() -> None:
    brief = valid_brief()
    brief["claimed_files"] = ["app.py", "app.py"]
    with pytest.raises(BriefError, match="duplicate claimed file"):
        validate_brief(brief)


def test_empty_acceptance_is_rejected() -> None:
    brief = valid_brief()
    brief["acceptance"] = []
    with pytest.raises(BriefError, match="acceptance"):
        validate_brief(brief)
