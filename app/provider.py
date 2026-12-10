# SPDX-License-Identifier: MIT

"""Data Layer nodes of ecat-sim itself (the simulated master's nodes are in app/dlnodes.py):

  ecat-sim/state      the app state as JSON text (read-only)
  ecat-sim/accesses   uint64, accesses to the simulated master so far (read-only)
"""


def register(registry, core):
    registry.add("state", "App state (JSON)", "json", core.state)
    registry.add("accesses", "Accesses to the simulated EtherCAT master since the app started", "uint64",
                 lambda: core.sim.count)
