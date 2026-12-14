#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Checks a device's Vulkan description against metal2vulkan's runtime floor.

    scripts/gpu-floor-check.py DEVICE.json [--profile NAME] [--floor DIR]

DEVICE.json is a Khronos profiles-schema document: `vulkaninfo --json` of the device (on the
phone, in Termux: `vulkaninfo --json` writes a file named for the device), or a gpuinfo.org
export. The floor is read from the working copy of metal2vulkan (`scripts/gpu-sources.sh
metal2vulkan` makes it in work/src/metal2vulkan; --floor names another), from
crates/metal2vulkan-runtime/src/floor.rs itself, so the list cannot drift from the code:

  - the required features (the table REQUIRED, and PORTABILITY where the device lists
    VK_KHR_portability_subset) and the required device extensions (DEVICE_EXTENSIONS);
  - the limits, as `limits()` states them, which this script writes out by hand: a limit that
    floor.rs adds, removes or renames makes the script stop with a message rather than answer
    for a floor that is not the code's;
  - the small floor (`small`: what a host asks for with M2V_SMALL_FLOOR): the same, but
    `shaderOutputLayer` not required and compute workgroups of the runtime's own largest.

Each line says PASS, FAIL or UNKNOWN (the document does not state it: a structure the device
does not expose, or an item a profile document does not carry, such as memory types). The
optional features a device may lack (each choosing a form or refusing one pipeline) are listed
as INFO. Nothing is inferred from the device's name.

Exit status: 0 above the floor, 1 above the small floor only, 2 below both (3: the script is out
of date with floor.rs, or the document cannot be read).
"""
import argparse
import json
import os
import re
import sys

REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
FLOOR_RS = "crates/metal2vulkan-runtime/src/floor.rs"
DISPATCH_RS = "crates/metal2vulkan/src/lower/dispatch.rs"


class Stale(Exception):
    """floor.rs is not the file this script was written against."""


def camel(member):
    head, *rest = member.split("_")
    return head + "".join(p[:1].upper() + p[1:] for p in rest)


def const_u32(text, name):
    m = re.search(r"const %s: u32 = ([0-9_]+);" % name, text)
    if not m:
        raise Stale("floor.rs has no `const %s: u32 = N;`" % name)
    return int(m.group(1).replace("_", ""))


class Floor:
    def __init__(self, root):
        path = os.path.join(root, FLOOR_RS)
        try:
            text = open(path, encoding="utf-8").read()
        except OSError as e:
            raise Stale("cannot read %s (%s): run scripts/gpu-sources.sh metal2vulkan" % (path, e))
        self.structures = dict(
            re.findall(r'\(@structure (\w+)\)\s*=>\s*\{\s*"(\w+)"\s*\}', text)
        )
        self.tables = {}
        for name, body in re.findall(r"const (\w+): &\[Feature\] =\s*&\[(.*?)\];", text, re.S):
            self.tables[name] = [
                (part, member) for part, member in re.findall(r"feature!\(\s*(\w+)\.(\w+)", body)
            ]
        for needed in ("REQUIRED", "PORTABILITY", "OPTIONAL"):
            if not self.tables.get(needed):
                raise Stale("floor.rs has no table %s" % needed)
        m = re.search(r"const DEVICE_EXTENSIONS: &\[&CStr\] = &\[(.*?)\];", text, re.S)
        if not m:
            raise Stale("floor.rs has no DEVICE_EXTENSIONS")
        self.extensions = [
            "VK_%s_%s" % (v.upper(), n) for v, n in re.findall(r"ash::(\w+)::(\w+)::NAME", m.group(1))
        ]
        self.textures = const_u32(text, "TEXTURES")
        self.level_elements = const_u32(text, "LEVEL_ELEMENTS")
        self.samplers = const_u32(text, "SAMPLERS")
        self.sampler_variants = const_u32(text, "SAMPLER_VARIANTS")
        self.sampler_arrays = const_u32(text, "SAMPLER_ARRAYS")
        self.invocations = const_u32(text, "WORKGROUP_INVOCATIONS")
        m = re.search(r"const WORKGROUP_SIZE: \[u32; 3\] = \[([0-9_, ]+)\];", text)
        if not m:
            raise Stale("floor.rs has no WORKGROUP_SIZE")
        self.workgroup_size = [int(x.replace("_", "")) for x in m.group(1).split(",")]
        self.timestamp_bits = const_u32(text, "TIMESTAMP_BITS")
        if not re.search(r"const SAMPLED_IMAGES: u32 =\s*crate::arrays::SAMPLED_ELEMENTS \+ TEXTURES;", text):
            raise Stale("SAMPLED_IMAGES is no longer SAMPLED_ELEMENTS + TEXTURES")
        arrays = open(os.path.join(root, "crates/metal2vulkan-runtime/src/arrays.rs"), encoding="utf-8").read()
        if not re.search(r"const SAMPLED_ELEMENTS: u32 = 2 \* TEXTURES;", arrays):
            raise Stale("SAMPLED_ELEMENTS is no longer 2 * TEXTURES")
        pass_rs = open(os.path.join(root, "crates/metal2vulkan-runtime/src/pass.rs"), encoding="utf-8").read()
        m = re.search(r"const MAX_COLOR_ATTACHMENTS: usize = (\d+);", pass_rs)
        if not m:
            raise Stale("pass.rs has no MAX_COLOR_ATTACHMENTS")
        self.color_attachments = int(m.group(1))
        m = re.search(r'const SMALL_WITHOUT: &str = "(\w+)";', text)
        self.small_without = m.group(1) if m else None
        # The small floor's workgroup: a number, or the translator's GRID_TILE_THREADS.
        m = re.search(r"const SMALL_WORKGROUP: u32 = ([0-9_]+);", text)
        if m:
            self.small_workgroup = int(m.group(1).replace("_", ""))
        elif re.search(r"const SMALL_WORKGROUP: u32 =\s*metal2vulkan::pipeline::GRID_TILE_THREADS;", text):
            dispatch = open(os.path.join(root, DISPATCH_RS), encoding="utf-8").read()
            self.small_workgroup = const_u32(dispatch, "GRID_TILE_THREADS")
        else:
            raise Stale("floor.rs has no SMALL_WORKGROUP")
        # The names `limits()` returns, in order; the script's own table must be the same.
        body = text[text.index("pub(crate) fn limits("):]
        body = body[: body.index("\n}\n")]
        self.limit_names = re.findall(r'^\s*"(\w+(?:\[\d\])?)",$', body, re.M)

    def struct(self, part):
        if part == "core":
            return "VkPhysicalDeviceFeatures"
        if part not in self.structures:
            raise Stale("floor.rs names no structure for `%s`" % part)
        return self.structures[part]


def merge(blocks):
    """The capability blocks of a profile, merged as khronos.rs merges them: booleans or, max* the
    larger, min* the smaller, a list the union."""
    out = {}

    def put(dst, key, value):
        if isinstance(value, dict):
            sub = dst.setdefault(key, {})
            if isinstance(sub, dict):
                for k, v in value.items():
                    put(sub, k, v)
        elif key not in dst:
            dst[key] = value
        else:
            old = dst[key]
            if isinstance(value, bool) and isinstance(old, bool):
                dst[key] = old or value
            elif isinstance(value, (int, float)) and isinstance(old, (int, float)) and not isinstance(value, bool):
                dst[key] = min(old, value) if key.startswith("min") else max(old, value)
            elif isinstance(value, list) and isinstance(old, list):
                dst[key] = old + [v for v in value if v not in old]

    for block in blocks:
        for key, value in block.items():
            put(out, key, value)
    return out


def load(path, profile):
    try:
        doc = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Stale("cannot read %s: %s" % (path, e))
    caps = doc.get("capabilities")
    if not isinstance(caps, dict):
        raise Stale("%s holds no `capabilities`: not a profiles-schema document" % path)
    profiles = doc.get("profiles") or {}
    if profile is None and len(profiles) == 1:
        profile = next(iter(profiles))
    if profile is not None:
        if profile not in profiles:
            raise Stale("no profile %r in %s (it has: %s)" % (profile, path, ", ".join(profiles) or "none"))
        names = profiles[profile].get("capabilities", [])
        blocks = [caps[n] for n in names if n in caps]
        api = profiles[profile].get("api-version")
    else:
        blocks = list(caps.values())
        api = None
    if not blocks:
        raise Stale("the profile names no capability block that %s holds" % path)
    return merge(blocks), api


def api_tuple(value):
    if isinstance(value, int):
        return (value >> 22, (value >> 12) & 0x3FF)
    m = re.match(r"(\d+)\.(\d+)", str(value or ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


class Report:
    def __init__(self):
        self.rows = []

    def add(self, verdict, small_verdict, name, device, needed):
        self.rows.append((verdict, small_verdict, name, device, needed))


def check(floor, device, api_hint):
    feats = device.get("features", {})
    props = device.get("properties", {})
    exts = device.get("extensions", {})
    base = props.get("VkPhysicalDeviceProperties", {})
    limits = base.get("limits", {})
    v12 = props.get("VkPhysicalDeviceVulkan12Properties", {})
    rep = Report()

    version = api_tuple(base.get("apiVersion", api_hint))
    if version is None:
        rep.add("UNKNOWN", "UNKNOWN", "Vulkan version", "not stated", "1.3")
    else:
        v = "PASS" if version >= (1, 3) else "FAIL"
        rep.add(v, v, "Vulkan version", "%d.%d" % version, "1.3")

    for name in floor.extensions:
        v = "PASS" if name in exts else "FAIL"
        rep.add(v, v, "extension " + name, "listed" if name in exts else "not listed", "listed")

    def feature(part, member):
        struct = feats.get(floor.struct(part))
        if struct is None:
            return None
        return bool(struct.get(camel(member), False))

    table = list(floor.tables["REQUIRED"])
    if "VK_KHR_portability_subset" in exts:
        table += floor.tables["PORTABILITY"]
    for part, member in table:
        name = "%s.%s" % (floor.struct(part), camel(member))
        got = feature(part, member)
        if got is None:
            rep.add("UNKNOWN", "UNKNOWN", name, "structure not stated", "true")
            continue
        v = "PASS" if got else "FAIL"
        small = "PASS (not required)" if (not got and camel(member) == floor.small_without) else v
        rep.add(v, small, name, str(got).lower(), "true")

    null_descriptor = feature("robustness2", "null_descriptor")
    occupancy = 0 if null_descriptor else 1
    storage = 2 * floor.textures + floor.level_elements
    sampled = 2 * floor.textures + floor.textures
    sampler_descriptors = floor.sampler_arrays * (floor.samplers + floor.sampler_variants)
    color = limits.get("maxColorAttachments", 0)
    wg = floor.workgroup_size
    table = [
        ("maxPerStageDescriptorUpdateAfterBindSampledImages", v12, sampled),
        ("maxDescriptorSetUpdateAfterBindSampledImages", v12, sampled),
        ("maxPerStageDescriptorUpdateAfterBindStorageImages", v12, storage),
        ("maxDescriptorSetUpdateAfterBindStorageImages", v12, storage),
        ("maxPerStageDescriptorUpdateAfterBindSamplers", v12, sampler_descriptors),
        ("maxDescriptorSetUpdateAfterBindSamplers", v12, sampler_descriptors),
        ("maxSamplerAllocationCount", limits, floor.samplers),
        ("maxPerStageUpdateAfterBindResources", v12, sampled + storage + occupancy + color),
        ("maxUpdateAfterBindDescriptorsInAllPools", v12, sampled + storage + occupancy + sampler_descriptors),
        ("maxComputeWorkGroupInvocations", limits, floor.invocations),
        ("maxComputeWorkGroupSize[0]", limits, wg[0]),
        ("maxComputeWorkGroupSize[1]", limits, wg[1]),
        ("maxComputeWorkGroupSize[2]", limits, wg[2]),
        ("timestampComputeAndGraphics", limits, 1),
        ("standardSampleLocations", limits, 1),
        ("maxColorAttachments", limits, floor.color_attachments),
        ("maxFragmentOutputAttachments", limits, floor.color_attachments),
    ]
    if [t[0] for t in table] != floor.limit_names:
        raise Stale(
            "limits() in floor.rs is %s; this script checks %s" % (floor.limit_names, [t[0] for t in table])
        )
    for name, source, needed in table:
        axis = re.match(r"(\w+)\[(\d)\]$", name)
        if axis:
            raw = source.get(axis.group(1))
            value = raw[int(axis.group(2))] if isinstance(raw, list) and len(raw) > int(axis.group(2)) else None
        else:
            value = source.get(name)
        if isinstance(value, bool):
            value = int(value)
        small_needed = min(needed, floor.small_workgroup) if name.startswith("maxComputeWorkGroup") else needed
        if value is None:
            rep.add("UNKNOWN", "UNKNOWN", name, "not stated", str(needed))
            continue
        v = "PASS" if value >= needed else "FAIL"
        s = "PASS" if value >= small_needed else "FAIL"
        rep.add(v, s, name, str(value), str(needed) if needed == small_needed else "%d (small floor %d)" % (needed, small_needed))

    families = device.get("queueFamiliesProperties", [])
    family = None
    for f in families:
        f = f.get("VkQueueFamilyProperties", f)
        flags = f.get("queueFlags", [])
        if isinstance(flags, int):
            ok = flags & 1 and flags & 2
        else:
            ok = "VK_QUEUE_GRAPHICS_BIT" in flags and "VK_QUEUE_COMPUTE_BIT" in flags
        if ok:
            family = f
            break
    if not families:
        rep.add("UNKNOWN", "UNKNOWN", "a queue family with graphics and compute", "not stated", "present")
    elif family is None:
        rep.add("FAIL", "FAIL", "a queue family with graphics and compute", "none", "present")
    else:
        rep.add("PASS", "PASS", "a queue family with graphics and compute", "present", "present")
        bits = family.get("timestampValidBits")
        v = "UNKNOWN" if bits is None else "PASS" if bits >= floor.timestamp_bits else "FAIL"
        rep.add(v, v, "timestampValidBits", str(bits), str(floor.timestamp_bits))
    rep.add("UNKNOWN", "UNKNOWN", "memory types (device-local, host-visible cached, ring)", "not in a profile document", "present")

    info = []
    for name, entries in sorted(floor.tables.items()):
        if name in ("REQUIRED", "PORTABILITY", "ENABLED"):
            continue
        for part, member in entries:
            got = feature(part, member)
            info.append((name, "%s.%s" % (floor.struct(part), camel(member)), "not stated" if got is None else str(got).lower()))
    return rep, info


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("device", help="vulkaninfo --json of the device (a Khronos profiles-schema document)")
    ap.add_argument("--profile", help="the profile of the document to check, where it holds several")
    ap.add_argument("--floor", default=os.path.join(REPO, "work/src/metal2vulkan"), help="metal2vulkan's working copy")
    ap.add_argument("--quiet", action="store_true", help="only the failures and the summary")
    args = ap.parse_args()
    try:
        floor = Floor(args.floor)
        device, api = load(args.device, args.profile)
        rep, info = check(floor, device, api)
    except Stale as e:
        print("gpu-floor-check: %s" % e, file=sys.stderr)
        return 3
    width = max(len(r[2]) for r in rep.rows)
    for verdict, small, name, got, needed in rep.rows:
        if args.quiet and verdict == "PASS":
            continue
        note = "" if verdict == small else "   [small floor: %s]" % small
        print("%-7s %-*s  device: %-22s needed: %s%s" % (verdict, width, name, got, needed, note))
    failed = [r for r in rep.rows if r[0] == "FAIL"]
    failed_small = [r for r in rep.rows if r[1] == "FAIL"]
    unknown = [r for r in rep.rows if r[0] == "UNKNOWN"]
    print()
    if not args.quiet:
        print("Optional features (a device without one is above the floor; each pipeline or draw that needs it is refused alone):")
        for table, name, got in info:
            print("  INFO  %-60s %-10s (%s)" % (name, got, table))
        print()
    print("floor:       %s (%d failing)" % ("PASS" if not failed else "FAIL", len(failed)))
    print("small floor: %s (%d failing; M2V_SMALL_FLOOR, the GPU for the apps alone)" % ("PASS" if not failed_small else "FAIL", len(failed_small)))
    print("not stated by the document: %d item(s); a PASS is not a guarantee for them" % len(unknown))
    total = min(floor.invocations, floor.invocations)
    inv = device.get("properties", {}).get("VkPhysicalDeviceProperties", {}).get("limits", {}).get("maxComputeWorkGroupInvocations")
    if inv is not None:
        print("a guest would be told maxTotalThreadsPerThreadgroup %d (the device's limit, at most %d)" % (min(inv, total), total))
    print("Only the device itself says more: its gpu-host.log names what it lacks (files/gpu-host.log).")
    return 0 if not failed else 1 if not failed_small else 2


if __name__ == "__main__":
    sys.exit(main())
