"""The code on the recovery sheet. It holds everything that is needed to open the vault again."""

import base64
import json
from dataclasses import asdict, dataclass

from . import legacy
from .messages import BurrowError
from .vault.state import VaultKeys, VaultLocation, VaultState


@dataclass(frozen=True)
class RecoveryCode:
    keys: VaultKeys
    second_backup: dict[str, str] | None = None
    # Unknown for codes that were printed by the first version of this program.
    location: VaultLocation | None = None

    @property
    def possible_locations(self) -> list[VaultLocation]:
        return [self.location] if self.location else [legacy.LOCATION, VaultLocation()]


def make_code(state: VaultState) -> str:
    content = {
        "keys": asdict(state.keys),
        "location": asdict(state.location),
        "second_backup": state.second_backup,
    }
    return base64.b64encode(json.dumps(content).encode()).decode()


def read_code(code: str) -> RecoveryCode:
    """Also reads the codes of the first version of this program."""
    try:
        content = json.loads(base64.b64decode("".join(code.split()), validate=True))
        if "keys" in content:
            return RecoveryCode(
                VaultKeys(**content["keys"]),
                content.get("second_backup"),
                VaultLocation(**content["location"]),
            )
        keys = VaultKeys(content["restic"], content["crypt1"], content["crypt2"])
        return RecoveryCode(keys, legacy.convert_second_backup(content.get("nas")))
    except (ValueError, TypeError, KeyError) as error:
        raise BurrowError("The recovery code is incomplete or has a typing error.") from error
