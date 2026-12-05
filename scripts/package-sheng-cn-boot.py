#!/usr/bin/env python3
"""Package the current full sheng FD and macOS payload in a qualified China ABL transport."""

import argparse
import gzip
import hashlib
from pathlib import Path
import re
import struct
import tempfile
import zlib

PAGE = 4096
SHIM_BYTES = 192
FD_BYTES = 3 << 20
MAX_INPUT_BYTES = 256 << 20


def read_boot(path):
    if not PAGE <= path.stat().st_size <= MAX_INPUT_BYTES:
        raise ValueError(f'{path}: boot image length outside bounds')
    image = path.read_bytes()
    kernel, _, ramdisk, _, second, _, _, page, version, _ = struct.unpack_from('<10I', image, 8)
    if image[:8] != b'ANDROID!' or page != PAGE or version != 0 or second != 0:
        raise ValueError(f'{path}: expected Android v0 with 4 KiB pages and no second stage')
    ramdisk_at = PAGE + kernel + (-kernel % PAGE)
    if not kernel or ramdisk_at + ramdisk > len(image):
        raise ValueError(f'{path}: kernel or ramdisk is truncated')
    return image[:PAGE], image[PAGE:PAGE + kernel], image[ramdisk_at:ramdisk_at + ramdisk]


def transport(kernel, shim_bytes=None):
    decoder = zlib.decompressobj(31)
    combined = decoder.decompress(kernel, PAGE + FD_BYTES + 1)
    shim, firmware = combined[:-FD_BYTES], combined[-FD_BYTES:]
    if (not decoder.eof or not 64 <= len(shim) <= PAGE or
            (shim_bytes is not None and len(shim) != shim_bytes) or
            shim[56:60] != b'ARMd' or firmware[40:44] != b'_FVH'):
        raise ValueError('Expected an ARM64 shim and a full 3 MiB UEFI FD')
    return shim, firmware, decoder.unused_data


def package(standard, donor, firmware, output, donor_sha256, max_bytes):
    if not re.fullmatch(r'[0-9a-f]{64}', donor_sha256):
        raise ValueError('Donor requires a lowercase SHA-256 pin')
    if donor.stat().st_size > MAX_INPUT_BYTES:
        raise ValueError('Donor boot image exceeds input size limit')
    with donor.open('rb') as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            digest.update(chunk)
    if digest.hexdigest() != donor_sha256:
        raise ValueError('Qualified CN donor SHA-256 mismatch')

    standard_header, standard_kernel, ramdisk = read_boot(standard)
    if len(ramdisk) < PAGE or ramdisk[:8] != b'UNXNFAT1':
        raise ValueError('Standard boot image does not carry a packed macOS payload')
    if firmware.stat().st_size != FD_BYTES:
        raise ValueError('New firmware must be the full 3 MiB sheng FD')
    fd = firmware.read_bytes()
    if transport(standard_kernel)[1] != fd:
        raise ValueError('Standard boot image and standalone FD came from different builds')

    header, donor_kernel, _ = read_boot(donor)
    ramdisk_address = struct.unpack_from('<I', header, 20)[0] or struct.unpack_from('<I', standard_header, 20)[0]
    if not struct.unpack_from('<I', header, 44)[0] or not ramdisk_address:
        raise ValueError('CN boot requires the donor OS version and a ramdisk load address')
    shim, _, dtbs = transport(donor_kernel, SHIM_BYTES)
    offset = count = 0
    while offset < len(dtbs):
        if len(dtbs) - offset < 40:
            raise ValueError('CN donor has a truncated FDT header')
        magic, length = struct.unpack_from('>II', dtbs, offset)
        if magic != 0xd00dfeed or not 40 <= length <= len(dtbs) - offset:
            raise ValueError(f'CN donor has an invalid FDT at offset {offset}')
        offset += length
        count += 1
    if count != 8:
        raise ValueError(f'Expected eight FDTs in the qualified CN donor, got {count}')

    kernel = gzip.compress(shim + fd, mtime=0) + dtbs
    header = bytearray(header)
    struct.pack_into('<I', header, 8, len(kernel))
    struct.pack_into('<I', header, 16, len(ramdisk))
    struct.pack_into('<I', header, 20, ramdisk_address)
    sha1 = hashlib.sha1()
    for section in (kernel, ramdisk, b''):
        sha1.update(section)
        sha1.update(struct.pack('<I', len(section)))
    header[576:608] = sha1.digest() + bytes(12)
    size = PAGE + len(kernel) + (-len(kernel) % PAGE) + len(ramdisk) + (-len(ramdisk) % PAGE)
    if size > max_bytes:
        raise ValueError(f'CN boot image is {size} bytes and exceeds the {max_bytes}-byte limit')
    with tempfile.TemporaryDirectory(prefix='sheng-cn-boot-', dir=output.parent) as temporary:
        pending = Path(temporary) / output.name
        with pending.open('wb') as stream:
            stream.write(header)
            for section in (kernel, ramdisk):
                stream.write(section)
                stream.write(bytes(-len(section) % PAGE))
        pending.replace(output)
    print(f'{output}: {size} bytes, {count} CN donor DTBs, current full FD and macOS payload')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('standard', 'donor', 'firmware', 'output'):
        parser.add_argument(name, type=Path)
    parser.add_argument('--donor-sha256', required=True)
    parser.add_argument('--max-bytes', type=int, required=True)
    args = parser.parse_args()
    try:
        package(args.standard, args.donor, args.firmware, args.output, args.donor_sha256, args.max_bytes)
    except (OSError, ValueError, zlib.error) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
