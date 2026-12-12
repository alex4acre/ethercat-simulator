# SPDX-License-Identifier: MIT

"""Realtime memory areas owned by the app (like the EtherCAT master's realtime_data/input and output).

The Python package has no API for this, so the C functions of libcomm_datalayer are called directly
(comm/datalayer/c/factory.h and owner.h). In the snap this needs the datalayer-shm plug, connected by hand:
    sudo snap connect ecat-sim:datalayer-shm rexroth-automationcore:datalayer-shm

Input: the owner writes, users (MOTION, PLC) read. Output: users write, the owner reads.
"""

import ctypes
import struct

INPUT, OUTPUT = 1, 2              # DLR_MEMORYTYPE


def _lib():
    import ctrlxdatalayer.clib
    lib = ctrlxdatalayer.clib.libcomm_datalayer
    vp, u8pp = ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(ctypes.c_uint8))
    lib.DLR_factoryCreateMemorySync.argtypes = [vp, ctypes.POINTER(vp), ctypes.c_char_p, vp, ctypes.c_size_t,
                                                ctypes.c_int]
    lib.DLR_factoryCreateMemorySync.restype = ctypes.c_int32
    lib.DLR_factoryDeleteMemorySync.argtypes = [vp, vp]
    lib.DLR_factoryDeleteMemorySync.restype = ctypes.c_int32
    lib.DLR_ownerSetMemoryMap.argtypes = [vp, vp]
    lib.DLR_ownerSetMemoryMap.restype = ctypes.c_int32
    lib.DLR_ownerBeginAccess.argtypes = [vp, u8pp, ctypes.c_uint32]
    lib.DLR_ownerBeginAccess.restype = ctypes.c_int32
    lib.DLR_ownerEndAccess.argtypes = [vp]
    lib.DLR_ownerEndAccess.restype = ctypes.c_int32
    return lib


def _result(code: int) -> str:
    from ctrlxdatalayer.variant import Result
    try:
        return Result(code).name
    except ValueError:
        return str(code)


class ShmError(Exception):
    pass


class RtArea:
    """One realtime memory area with its memory map (the recorded map flatbuffers, unchanged)."""

    def __init__(self, factory, provider, address: str, size: int, mem_type: int, map_fbs: bytes, revision: int):
        from ctrlxdatalayer.variant import Variant
        self.lib = _lib()
        self.address, self.size, self.mem_type, self.revision = address, size, mem_type, revision
        self.factory = factory.get_handle()
        self.owner = ctypes.c_void_p()
        provider_handle = provider._Provider__provider          # the Python wrapper keeps it private
        r = self.lib.DLR_factoryCreateMemorySync(self.factory, ctypes.byref(self.owner), address.encode(),
                                                 provider_handle, size, mem_type)
        if r != 0:
            raise ShmError(f"creating the realtime area {address} failed: {_result(r)}")
        self.map_variant = Variant()
        self.map_variant.set_flatbuffers(bytearray(map_fbs))
        r = self.lib.DLR_ownerSetMemoryMap(self.owner, self.map_variant.get_handle())
        if r != 0:
            self.close()
            raise ShmError(f"setting the memory map of {address} failed: {_result(r)}")

    def write(self, image: bytes):
        p = ctypes.POINTER(ctypes.c_uint8)()
        r = self.lib.DLR_ownerBeginAccess(self.owner, ctypes.byref(p), self.revision)
        if r != 0:
            raise ShmError(f"{self.address}: begin access failed: {_result(r)}")
        try:
            ctypes.memmove(p, bytes(image[:self.size]), min(len(image), self.size))
        finally:
            self.lib.DLR_ownerEndAccess(self.owner)

    def read(self) -> bytes:
        p = ctypes.POINTER(ctypes.c_uint8)()
        r = self.lib.DLR_ownerBeginAccess(self.owner, ctypes.byref(p), self.revision)
        if r != 0:
            raise ShmError(f"{self.address}: begin access failed: {_result(r)}")
        try:
            return ctypes.string_at(p, self.size)
        finally:
            self.lib.DLR_ownerEndAccess(self.owner)

    def close(self):
        if self.owner:
            self.lib.DLR_factoryDeleteMemorySync(self.factory, self.owner)
            self.owner = ctypes.c_void_p()


# --- values in a process image, by memory map variable ---------------------------------------------------

_INT = {"sint": "b", "usint": "B", "byte": "B", "int": "h", "uint": "H", "word": "H", "dint": "i", "udint": "I",
        "dword": "I", "lint": "q", "ulint": "Q", "lword": "Q", "real": "f", "lreal": "d"}


def _bits(size: int) -> bool:
    """A field narrower than a byte (ENI BIT2 ... BIT7): an unsigned number at any bit offset."""
    return 1 < size < 8


def get(image: bytes, var: dict):
    """The value of a map variable ({"name", "bitoffset", "bitsize", "type"}) in image."""
    off, size = var["bitoffset"], var["bitsize"]
    t = var.get("type", "").rsplit("/", 1)[-1]
    if size == 1 or t in ("bool", "bit"):
        return bool(image[off // 8] >> (off % 8) & 1)
    if _bits(size):
        return int.from_bytes(image[off // 8:off // 8 + 2], "little") >> (off % 8) & ((1 << size) - 1)
    fmt = _INT.get(t)
    data = image[off // 8:off // 8 + size // 8]
    if fmt and struct.calcsize(fmt) * 8 == size and off % 8 == 0:
        return struct.unpack("<" + fmt, data)[0]
    return list(data)


def put(image: bytearray, var: dict, value):
    """Raises ValueError when the value doesn't fit the variable (kind or range); the image is unchanged then."""
    off, size = var["bitoffset"], var["bitsize"]
    t = var.get("type", "").rsplit("/", 1)[-1]
    number = isinstance(value, (int, float))             # also bool
    bad = ValueError(f"{var['name']}: can't write {value!r} as {t or size} ({size} bits)")
    if size == 1 or t in ("bool", "bit"):
        if not number:
            raise bad
        if value:
            image[off // 8] |= 1 << (off % 8)
        else:
            image[off // 8] &= ~(1 << (off % 8)) & 0xFF
        return
    fmt = _INT.get(t)
    if fmt not in ("f", "d") and isinstance(value, float):
        if not value.is_integer():
            raise bad
        value = int(value)
    if _bits(size):
        if not number or not 0 <= value < 1 << size:
            raise bad
        n = len(image[off // 8:off // 8 + 2])
        v = int.from_bytes(image[off // 8:off // 8 + n], "little") & ~(((1 << size) - 1) << (off % 8))
        image[off // 8:off // 8 + n] = (v | value << (off % 8)).to_bytes(n, "little")
    elif number and fmt and struct.calcsize(fmt) * 8 == size and off % 8 == 0:
        try:
            image[off // 8:off // 8 + size // 8] = struct.pack("<" + fmt, value)
        except (struct.error, OverflowError):
            raise bad from None
    elif isinstance(value, (list, bytes, bytearray)) and off % 8 == 0 and size % 8 == 0 \
            and not (fmt and struct.calcsize(fmt) * 8 == size):
        image[off // 8:off // 8 + size // 8] = bytes(value)[:size // 8].ljust(size // 8, b"\0")
    else:
        raise bad
