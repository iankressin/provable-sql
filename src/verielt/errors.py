from pathlib import Path
from typing import Self

from pydantic import ValidationError


class VerieltError(Exception):
    @classmethod
    def at(cls, source: Path, field: str, message: str) -> Self:
        return cls(f"{source}: {field}: {message}")

    @classmethod
    def from_validation(cls, source: Path, exc: ValidationError) -> Self:
        problems = "; ".join(
            f"{field_path(error['loc'])}: {error['msg']}" for error in exc.errors()
        )
        return cls(f"{source}: {problems}")


class ContractError(VerieltError):
    pass


class PolicyError(VerieltError):
    pass


class MalformedEvidence(VerieltError):
    pass


class KeyFileError(VerieltError):
    """A key file that is missing, unreadable, not Ed25519, or would be overwritten."""


class TraceError(VerieltError):
    pass


def field_path(loc: tuple[int | str, ...]) -> str:
    path = ""
    for part in loc:
        if isinstance(part, int):
            path += f"[{part}]"
        else:
            path += f".{part}" if path else part
    return path
