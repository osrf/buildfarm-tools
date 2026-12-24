"""Which tab each data set belongs on."""

from collections.abc import Sequence
from typing import NamedTuple

CI_SERVER = "ci.ros2.org"
BUILD_SERVER = "build.ros2.org"


class Distro(NamedTuple):
    name: str   # e.g. "rolling"
    view: str   # its build.ros2.org view, e.g. "Rci"
    label: str  # tab title


def tab_for(server: str, grp: str, distros: Sequence[Distro]) -> str:
    """Tab slug for a Jenkins section."""
    if server == CI_SERVER and grp == "nightly":
        return "ci"
    for d in distros:
        if server == BUILD_SERVER and grp == d.view:
            return d.name
    return f"{server}-{grp}".replace(".", "-")
