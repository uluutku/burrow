"""Where Burrow keeps its own files on this computer."""

import os
from dataclasses import dataclass

from .engine.engine import EngineFolders


@dataclass(frozen=True)
class Folders:
    profile: str
    programs: str

    @classmethod
    def default(cls) -> "Folders":
        project = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return cls(os.path.join(os.environ["LOCALAPPDATA"], "Burrow"), os.path.join(project, "bin"))

    def _in_profile(self, name: str) -> str:
        return os.path.join(self.profile, name)

    @property
    def key_file(self) -> str:
        return self._in_profile("vault.key")

    @property
    def settings(self) -> str:
        return self._in_profile("settings.json")

    @property
    def packs(self) -> str:
        return self._in_profile("packs.json")

    @property
    def log(self) -> str:
        return self._in_profile("burrow.log")

    @property
    def extras(self) -> str:
        return self._in_profile("extras")

    @property
    def buffer(self) -> str:
        return self._in_profile("buffer")

    @property
    def cache(self) -> str:
        return self._in_profile("cache")

    @property
    def engine(self) -> EngineFolders:
        return EngineFolders(self.programs, self.cache, self.profile)
