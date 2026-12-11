# SPDX-License-Identifier: MIT

"""Flatbuffers the core builds itself for a bus from an ENI: node metadata and memory maps.
Uses the ctrlx-fbs package (comm.datalayer), which the snap bundles; the VM has none, so the unit tests use the
JSON forms and tests/integration/dl_check.py checks these against the recorded bytes."""


def _metadata(b, meta: dict) -> int:
    """meta: the JSON form; "extensions": [{"key", "value"}]; displayName/unit left out when the key is absent
    (node metadata), written as "" when present and empty (memory map rows, as the master writes them)."""
    from comm.datalayer import AllowedOperations, Extension, Metadata, NodeClass, Reference
    exts = []
    for e in meta.get("extensions") or []:
        k, v = b.CreateString(e["key"]), b.CreateString(e["value"])
        Extension.Start(b)
        Extension.AddKey(b, k)
        Extension.AddValue(b, v)
        exts.append(Extension.End(b))
    ext_vec = None
    if exts:
        Metadata.StartExtensionsVector(b, len(exts))
        for e in reversed(exts):
            b.PrependUOffsetTRelative(e)
        ext_vec = b.EndVector()
    refs = []
    for r in meta.get("references") or []:
        t, a = b.CreateString(r.get("type", "")), b.CreateString(r.get("targetAddress", ""))
        Reference.Start(b)
        Reference.AddType(b, t)
        Reference.AddTargetAddress(b, a)
        refs.append(Reference.End(b))
    Metadata.StartReferencesVector(b, len(refs))
    for r in reversed(refs):
        b.PrependUOffsetTRelative(r)
    ref_vec = b.EndVector()
    strings = {k: b.CreateString(meta[k]) for k in ("description", "descriptionUrl", "displayName", "unit") if k in meta}
    ops = meta.get("operations") or {}
    AllowedOperations.Start(b)
    for k, add in (("read", AllowedOperations.AddRead), ("write", AllowedOperations.AddWrite),
                   ("create", AllowedOperations.AddCreate), ("delete", AllowedOperations.AddDelete),
                   ("browse", AllowedOperations.AddBrowse)):
        add(b, bool(ops.get(k)))
    ops_off = AllowedOperations.End(b)
    Metadata.Start(b)
    Metadata.AddNodeClass(b, getattr(NodeClass.NodeClass, meta.get("nodeClass", "Variable")))
    Metadata.AddOperations(b, ops_off)
    for k, add in (("description", Metadata.AddDescription), ("descriptionUrl", Metadata.AddDescriptionUrl),
                   ("displayName", Metadata.AddDisplayName), ("unit", Metadata.AddUnit)):
        if k in strings:
            add(b, strings[k])
    from comm.datalayer import DisplayFormat
    Metadata.AddDisplayFormat(b, getattr(DisplayFormat.DisplayFormat, meta.get("displayFormat", "Auto")))
    if ext_vec is not None:
        Metadata.AddExtensions(b, ext_vec)
    Metadata.AddReferences(b, ref_vec)
    return Metadata.End(b)


def metadata(meta: dict) -> bytes:
    """types/datalayer/metadata flatbuffers from its JSON form."""
    import flatbuffers
    b = flatbuffers.Builder(256)
    b.Finish(_metadata(b, meta))
    return bytes(b.Output())


def memory_map(m: dict) -> bytes:
    """types/datalayer/memory_map flatbuffers from its JSON form (app/master.py Master.memory_map)."""
    import flatbuffers
    from comm.datalayer import MemoryMap, Variable
    b = flatbuffers.Builder(4096)
    offs = []
    for v in m["variables"]:
        meta = _metadata(b, v["metadata"]) if v.get("metadata") else None
        name, typ = b.CreateString(v["name"]), b.CreateString(v.get("type", ""))
        Variable.Start(b)
        Variable.AddName(b, name)
        Variable.AddBitoffset(b, v["bitoffset"])
        Variable.AddBitsize(b, v["bitsize"])
        Variable.AddType(b, typ)
        if meta is not None:
            Variable.AddMetadata(b, meta)
        offs.append(Variable.End(b))
    MemoryMap.StartVariablesVector(b, len(offs))
    for o in reversed(offs):
        b.PrependUOffsetTRelative(o)
    vec = b.EndVector()
    MemoryMap.Start(b)
    MemoryMap.AddVariables(b, vec)
    MemoryMap.AddRevision(b, m.get("revision", 0))
    MemoryMap.AddDisableInputImage(b, bool(m.get("disableInputImage")))
    b.Finish(MemoryMap.End(b))
    return bytes(b.Output())
