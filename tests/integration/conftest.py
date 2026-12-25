# SPDX-License-Identifier: Apache-2.0
"""How the integration tests may be divided over pytest-xdist workers (#190).

These files share the host's container names, networks and ports. With
``--dist loadgroup`` each file is therefore one group, run in order by one
worker. A file whose tests can run beside each other says so with
``SPREAD_OVER_WORKERS = True``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if not config.pluginmanager.hasplugin("xdist"):  # the live workflow has none
        return
    for item in items:
        if item.path.parent == HERE and not spread(item):
            item.add_marker(pytest.mark.xdist_group(item.path.name))


def spread(item: pytest.Item) -> bool:
    module = item.getparent(pytest.Module)
    return module is not None and getattr(module.obj, "SPREAD_OVER_WORKERS", False) is True
