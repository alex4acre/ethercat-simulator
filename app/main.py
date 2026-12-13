# SPDX-License-Identifier: MIT

"""EtherCAT Simulator: stands in for the EtherCAT master's Data Layer tree and logs every access.

The app takes the place of the EtherCAT master app (only one app can own its paths): install it only on a ctrlX
without the EtherCAT master app. It serves the recorded master (app/data/master.jsonl) and its realtime areas;
the realtime areas need the datalayer-shm plug, connected by hand:
    sudo snap connect ecat-sim:datalayer-shm rexroth-automationcore:datalayer-shm

In the snap: UI at https://<ctrlx>/ecat-sim, settings in the app data of the active configuration
(ecat-sim/config.json), access log in $SNAP_COMMON/logs.

Development with a simulated ctrlX:  ECAT_SIM_FAKE=1 python3 -m app.main
                                     -> http://127.0.0.1:12387/ecat-sim/?token=dev
"""

import os

import app
from app import rtbundle, web
from app.core import Core
from app.fake import FakeBus, demo_accesses
from app.framework.runtime import Runtime

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main():
    rt = Runtime(app.NAME, env=app.ENV, port=app.PORT, src=SRC)
    data_dir = rt.data_dir()
    if not data_dir:
        return                                   # stopped while waiting for the active configuration
    dl = rt.start_datalayer(fake=FakeBus)
    rt.at_stop(dl.close)

    if dl.provider is not None and os.environ.get("ECAT_SIM_RT", "1") != "0":     # 0: own timer
        rt.at_stop(rtbundle.close)
        if rtbundle.connect(dl.system, wait=20):
            rt.log("The bus runs in the realtime bundle")
        else:
            rt.log(f"The bus runs on an own timer until the realtime bundle is there: {rtbundle.error}")
    recording = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "master.jsonl")
    core = Core(data_dir, dl.bus, recording, rt.common_dir("logs"), log=rt.log,
                first_mode="off" if dl.provider is not None else "simulated")
    rt.at_stop(core.stop)
    if dl.provider is not None:
        from app.framework.provider import NodeRegistry
        from app.provider import register
        registry = NodeRegistry(dl.provider, app.NAME, log=rt.log)
        register(registry, core)
        rt.at_stop(registry.clear)
        core.serve(dl.system, dl.provider)
    elif rt.fake:
        demo_accesses(core.sim)
    rt.log(f"Configuration: {core.settings.path}; access log: {core.log_path}")

    web.core = core
    web.RequestHandler.www_dir = rt.bundled("www")
    rt.serve(web.RequestHandler)
    rt.every(5, core.settings.reload_if_changed)
    rt.every(5, core.update_cycle)
    if dl.provider is not None and os.environ.get("ECAT_SIM_RT", "1") != "0":
        rt.every(5, core.check_realtime)
    rt.run()


if __name__ == "__main__":
    main()
