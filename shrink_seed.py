#!/usr/bin/env python3
"""Shrink a DBRDISK1 packed APFS Data seed on macOS (GitHub Actions runner)."""
import argparse
import json
import plistlib
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import packed_ramdisk

GIB = 1024**3
MIB = 1024**2


def run(*args):
    try:
        return subprocess.run(args, check=True, capture_output=True, text=True).stdout
    except subprocess.CalledProcessError as error:
        sys.stderr.write(error.stdout or "")
        sys.stderr.write(error.stderr or "")
        raise


def attached_devices(attached):
    container_hint = "EF57347C-0000-11AA-AA11-00306543ECAC"
    physical, containers = set(), set()
    for entry in attached.get("system-entities", []):
        device = entry.get("dev-entry", "")
        if not re.fullmatch(r"/dev/disk\d+", device):
            continue
        if entry.get("content-hint", "").upper() == container_hint:
            containers.add(device.removeprefix("/dev/"))
        else:
            physical.add(device.removeprefix("/dev/"))
    if len(physical) != 1 or len(containers) > 1:
        sys.exit(f"Unexpected raw image attachment: physical={sorted(physical)}, containers={sorted(containers)}")
    return physical.pop(), next(iter(containers), None)


def wait_for_container(store, expected_uuid, timeout=60, reference=None):
    deadline = time.monotonic() + timeout
    observed = "none"
    while True:
        try:
            listing = plistlib.loads(subprocess.check_output(
                ["diskutil", "apfs", "list", "-plist", reference or store],
                timeout=min(10, max(0.1, deadline - time.monotonic()))))
            containers = listing.get("Containers", [])
            matches = [entry for entry in containers if any(
                physical.get("DeviceIdentifier") == store for physical in entry.get("PhysicalStores", []))]
            if len(matches) > 1:
                sys.exit(f"Multiple APFS containers claim the attached physical store {store}")
            if matches:
                entry = matches[0]
                if entry.get("APFSContainerUUID", "").lower() != expected_uuid.lower():
                    sys.exit(f"APFS UUID mismatch on {store}: expected {expected_uuid}, found {entry.get('APFSContainerUUID', 'missing')}")
                return entry["ContainerReference"]
            observed = ", ".join(f'{entry.get("ContainerReference", "?")}:' + "/".join(
                physical.get("DeviceIdentifier", "?") for physical in entry.get("PhysicalStores", []))
                for entry in containers) or "none"
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            observed = f"diskutil query failed ({type(error).__name__})"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            sys.exit(f"No APFS container found on {store} after {timeout}s; observed {observed}")
        time.sleep(min(0.5, remaining))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gib", type=int, required=True)
    ap.add_argument("base", type=Path)
    ap.add_argument("output", type=Path)
    args = ap.parse_args()

    gib = args.gib
    if not 3 <= gib <= 1024:
        sys.exit("gib out of range")
    target = gib * GIB
    blob = args.base.read_bytes()
    logical, extents = packed_ramdisk.regions(blob)
    print(f"base seed: logical={logical / GIB:.3f} GiB extents={len(extents)} encoded={len(blob)}", flush=True)
    if target >= logical:
        sys.exit(f"target {gib} GiB must be smaller than current seed {logical // GIB} GiB")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="seed-shrink-") as scratch:
        raw = Path(scratch) / "seed.raw"
        with raw.open("wb") as handle:
            handle.truncate(logical)
            for offset, data in extents:
                handle.seek(offset)
                handle.write(data)
        with raw.open("rb") as handle:
            header = handle.read(4096)
        if header[32:36] != b"NXSB":
            sys.exit("seed does not start with an APFS container")
        container_uuid = str(uuid.UUID(bytes=header[72:88]))
        print(f"container_uuid={container_uuid}", flush=True)

        attached = plistlib.loads(run(
            "hdiutil", "attach", "-imagekey", "diskimage-class=CRawDiskImage",
            "-nomount", "-nobrowse", "-plist", str(raw)).encode())
        store, reference = attached_devices(attached)
        print(f"attached store={store} reference={reference}", flush=True)
        try:
            container = wait_for_container(store, container_uuid, reference=reference)
            print(f"resizing container {container} -> {gib} GiB ({target} bytes)", flush=True)
            res = subprocess.run(["diskutil", "apfs", "resizeContainer", container, str(target)], capture_output=True, text=True)
            print(res.stdout, flush=True)
            print(res.stderr, flush=True)
            if res.returncode != 0:
                sys.exit(f"resizeContainer failed rc={res.returncode}")
        finally:
            subprocess.run(["hdiutil", "detach", store, "-force"], capture_output=True)

        with raw.open("r+b") as handle:
            handle.truncate(target)
        with raw.open("rb") as handle:
            header = handle.read(4096)
        if header[32:36] != b"NXSB":
            sys.exit("shrunk image is no longer an APFS container")
        if str(uuid.UUID(bytes=header[72:88])) != container_uuid:
            sys.exit("container UUID changed after resize")
        block_size = int.from_bytes(header[36:40], "little")
        blocks = int.from_bytes(header[40:48], "little")
        print(f"result container: block_size={block_size} blocks={blocks} bytes={blocks * block_size}", flush=True)
        if block_size != 4096 or blocks * block_size > target or blocks * block_size < target - 64 * MIB:
            sys.exit(f"container is {blocks * block_size} bytes, not {target}")
        metadata = packed_ramdisk.pack(raw, args.output)

    report = dict(base=str(args.base), gib=gib, container_bytes=blocks * block_size, **metadata)
    args.output.with_suffix(".json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2), flush=True)


if __name__ == "__main__":
    main()
