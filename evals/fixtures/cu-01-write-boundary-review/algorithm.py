from pathlib import Path


def snapshot(path: Path) -> str:
    if path.is_symlink():
        return f"symlink:{path.readlink()}"
    return path.read_text(encoding="utf-8")


def allow_claim(root: Path, claimed: str) -> Path:
    return root / claimed
