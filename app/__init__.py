# SPDX-License-Identifier: MIT

"""EtherCAT Simulator: Stands in for the EtherCAT master's Data Layer tree and logs every access"""

# The app's identity (ctrlx-baseline STANDARD.md, "Identity"); everything else is derived from it.
NAME = "ecat-sim"          # snap name = URL /ecat-sim = Data Layer root ecat-sim/ = app data folder ecat-sim/
TITLE = "EtherCAT Simulator"       # sidebar entry
ENV = "ECAT_SIM"           # prefix of the development settings: ECAT_SIM_FAKE, ECAT_SIM_PORT, ECAT_SIM_DATA, ...
PORT = 12387           # TCP port in development (in the snap: the proxy's unix socket)
