import os
import shutil
import tempfile
from collections.abc import Iterator

import pytest

from .lab import Lab

_PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def lab_without_vault() -> Iterator[Lab]:
    root = os.path.realpath(tempfile.mkdtemp(prefix="burrow-"))
    # The project is often on another disk than the temporary files, which is what moves need.
    outputs = os.path.join(_PROJECT, ".test-output")
    os.makedirs(outputs, exist_ok=True)
    other_disk = tempfile.mkdtemp(dir=outputs)
    lab = Lab(root, other_disk)
    try:
        yield lab
    finally:
        lab.close()
        for folder in (root, other_disk):
            shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture(scope="session")
def prepared_vault() -> Iterator[str]:
    root = os.path.realpath(tempfile.mkdtemp(prefix="burrow-"))
    lab = Lab(root, root)
    lab.set_up()
    lab.close()
    yield root
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def lab(lab_without_vault: Lab, prepared_vault: str) -> Lab:
    lab_without_vault.use_prepared_vault(prepared_vault)
    return lab_without_vault
