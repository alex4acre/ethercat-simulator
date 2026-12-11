# SPDX-License-Identifier: MIT

"""A simulated ctrlX DRIVE on SoE (ServoDrive profile): procedure commands and the cyclic status word.

Behaviour from the ctrlX DRIVE functions manual (R911425358, ch. 8.3 Command processing) and the parameter
reference (R911425449: S-0-0099, S-0-0134, S-0-0135), checked against the real XCS2 on .22:

Procedure commands (attribute bit 19; listed in S-0-0025):
  the master writes the command parameter: 3 = start, 1 = interrupt, 0 = clear (the master always clears).
  The drive acknowledges in the parameter's data status: 7 = in process, then 3 = executed (or 0xF = error);
  interrupted: 5. When 7 changes to executed or error, the command change bit is set (S-0-0135 bit 5); it is
  cleared when the master writes 0. On the real drive S-0-0099 went 0 -> 7 -> (3) -> 0 within ~0.2 s.

Control word S-0-0134 (MDT): bit 15 Drive On, bit 14 Drive enable, bit 13 Drive Halt (0 = halt),
  bits 8/9/11 operation mode.
Status word S-0-0135 (AT): bits 15/14 ready: 10 = control + power ready (Ab), 11 = in operation, torque on (AF);
  bit 13 class 1 error, bit 12 class 2 warning, bit 11 class 3 message (kept from the recording), bits 10-8 actual
  operation mode, bit 5 command change bit, bit 3 drive follows command values.
Actual position follows the commanded position while the drive is in AF and not halted; diagnostic number
  A0012 (Ab) / A0010 (Drive Halt) / A0102 (position control).
"""

import time

COMMAND_BIT = 1 << 19
EXECUTED, IN_PROCESS, INTERRUPTED, ERROR = 0x3, 0x7, 0x5, 0xF


def diag(code: str) -> int:
    """'A0012' -> the diagnostic number as the drive sends it (0xC00A0012, as the real XCS2 codes it)."""
    return 0xC00A0000 | int(code[1:], 16)


class SoeDrive:

    def __init__(self, pos: int, name: str, soe: dict, variables: dict, command_time=0.1, clock=time.monotonic):
        """soe: (pos, idn) -> {"attribute", "value"} of the recording; variables: process data name -> variable,
        both areas ("input"/"output", var) found by the device name prefix."""
        self.pos, self.name, self.clock, self.command_time = pos, name, clock, command_time
        self.commands = {idn for (p, idn), v in soe.items()
                         if p == pos and v.get("attribute") and int.from_bytes(bytes(v["attribute"]), "little") & COMMAND_BIT}
        self.state = {}          # idn -> data status
        self.started = {}        # idn -> clock when started
        self.change_bit = False
        self.vars = variables

    # --- acyclic: command parameters -----------------------------------------------------------------

    def is_command(self, idn) -> bool:
        return idn in self.commands

    def write_command(self, idn: int, data: bytes) -> str:
        v = (data[0] if data else 0) & 3
        now = self.clock()
        if v == 3:
            if self.state.get(idn, 0) not in (IN_PROCESS, EXECUTED, ERROR):
                self.state[idn], self.started[idn] = IN_PROCESS, now
            return "started"
        if v == 1:
            if self.state.get(idn) == IN_PROCESS:
                self.state[idn] = INTERRUPTED
            return "interrupted"
        self.state[idn] = 0
        self.started.pop(idn, None)
        self.change_bit = any(s in (EXECUTED, ERROR) for s in self.state.values())
        return "cleared"

    def data_state(self, idn: int) -> int:
        self._advance()
        return self.state.get(idn, 0)

    def _advance(self):
        now = self.clock()
        for idn, s in self.state.items():
            if s == IN_PROCESS and now - self.started.get(idn, now) >= self.command_time:
                self.state[idn] = EXECUTED          # no simulated errors: every command succeeds
                self.change_bit = True

    # --- cyclic: status word and actual values --------------------------------------------------------

    def _var(self, suffix):
        for name, (area, v) in self.vars.items():
            if name.endswith(suffix):
                return area, v
        return None

    def cycle(self, images: dict, get, put):
        """One bus cycle: read the master's output image, update the drive's input image."""
        self._advance()
        cw_var, sw_var = self._var(".Servodrive_profile_Control_word"), self._var(".Servodrive_profile_Status_word")
        if not cw_var or not sw_var:
            return
        cw = get(images[cw_var[0]], cw_var[1]) or 0
        sw = get(images[sw_var[0]], sw_var[1]) or 0
        on, enable, run = bool(cw & 0x8000), bool(cw & 0x4000), bool(cw & 0x2000)
        af = on and enable
        new = sw & 0x1800                          # class 2/3 bits as recorded
        new |= 0xC000 if af else 0x8000
        new |= ((cw >> 8) & 3) << 8 | ((cw >> 11) & 1) << 10      # actual operation mode = commanded one
        if self.change_bit:
            new |= 0x20
        following = af and run
        if following:
            new |= 0x08
        put(images[sw_var[0]], sw_var[1], new)
        cmd, act = self._var(".Cyclic_Position_control_Command_value"), self._var(".Position_Controller_Position_actual_value")
        if following and cmd and act:
            put(images[act[0]], act[1], get(images[cmd[0]], cmd[1]))
        dv = self._var(".Diagnostic_message_Number")
        if dv:
            put(images[dv[0]], dv[1], diag("A0102" if following else "A0010" if af else "A0012"))
