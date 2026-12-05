#!/usr/bin/env python3
"""Exercise the sheng RAM changes against scratch copies of the build sources."""

import argparse
import ctypes
import gzip
import hashlib
from pathlib import Path
import os
import re
import runpy
import shutil
import struct
import subprocess
import sys
import tempfile
try:
    from tomllib import loads as load_toml
except ModuleNotFoundError:
    from toml import loads as load_toml

DEVICE = Path(__file__).resolve().parents[1]
APPLY = DEVICE / 'scripts/apply-12g-ram-patches.py'
PATCH = runpy.run_path(str(APPLY))
SIX, TEN = 0x180000000, 0x280000000
TAIL, END_12G = 0xa00000000, 0xb00000000


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def copy_paths(source, destination, paths):
    for name in paths:
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, target)


def copy_darwinboot(source, destination, gitlink):
    paths = ('DarwinBootPkg/Driver/DarwinBoot.c', 'DarwinBootPkg/Driver/WindowSize.h',
             'DarwinBootPkg/Driver/MemoryWindow.h', 'Test/test-adt-window.py', 'Test/test-memory-window.py')
    if all((source / path).is_file() for path in paths):
        copy_paths(source, destination, paths)
        return
    revision = subprocess.check_output(('git', '-C', source, 'rev-parse', 'HEAD'), text=True).strip()
    assert revision == gitlink, 'Missing DarwinBoot files and local HEAD differs from the core gitlink'
    for path in paths:
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(subprocess.check_output(('git', '-C', source, 'show', f'{revision}:{path}')))
    print(f'DarwinBoot worktree files absent, using pinned Git objects at {revision[:12]}', flush=True)


def replace_fixture(path, before, after):
    text = path.read_text()
    assert text.count(before) == 1, f'{path}: missing or ambiguous host fixture anchor'
    path.write_text(text.replace(before, after))


def check_uefi(uefi, work):
    script = uefi / PATCH['MEMORY_MAP'] / 'Test/test_memory_map.py'
    replace_fixture(script, "    (inc / 'FdtLib.h').write_text(r'''", """    (inc / 'DebugLib.h').write_text('''
#define DEBUG_INFO 0
#define DEBUG_WARN 0
static inline void HostDebug(unsigned level, const char *format, ...) { (void)level; (void)format; }
#define DEBUG(args) HostDebug args
''')
    (inc / 'FdtLib.h').write_text(r'''
#define FDT_ERR_NOTFOUND 1""")
    replace_fixture(script, "        if status is not None:\n", '''        if not ranges:
            prop('size', struct.pack('>Q', 0x100000))
        if status is not None:
''')
    replace_fixture(script, """            d.Address + d.Length <= 0xA00000000
            for d in ram_12g if d.MemoryType == CONV
        ), '12 GiB Conv RAM must remain capped at 0xA00000000'""", """            d.Address + d.Length <= 0xB00000000
            for d in ram_12g if d.MemoryType == CONV
        ), '12 GiB Conv RAM must remain capped at 0xB00000000'""")
    replace_fixture(script, 'capped <= 0xA00000000)', 'capped <= 0xB00000000)')
    replace_fixture(script,
                    '        assert any(d.Address == 0x8B9000000 and d.Length == 0x00D00000 for d in high_conv_12g), high_conv_12g',
                    '        assert not any(d.Address < 0x8C0000000 and d.Address + d.Length > 0x8B9000000 for d in high_conv_12g), high_conv_12g')
    fixture = runpy.run_path(str(script))
    fixture['main']()

    host = work / 'uefi-host'
    host.mkdir()
    lib = fixture['compile_host'](host)
    build_fdt, run_case = fixture['build_fdt'], fixture['run_case']
    address = 0x8f0000000
    low = [(0x80000000, 0x80000000), (0x880000000, 0x39d00000)]
    high = [(0x8c0000000, 0xc00000000 - 0x8c0000000)]

    def fdt(ranges, ddr, reserved=(), memreserve=(), initrd=(0xaa000000, 0xaeb00000)):
        return build_fdt(ranges, reserved, memreserve, *initrd, ddr_size=ddr)

    def conv(descriptors):
        return sorted((item.Address, item.Address + item.Length) for item in descriptors
                      if item.MemoryType == fixture['CONV'])

    assert conv(run_case(lib, address, fdt(low + high, 8)))[-1][1] == TAIL
    assert conv(run_case(lib, address, fdt(low + high, 16)))[-1][1] == TAIL
    split = [(0x9e0000000, 0xc00000000 - 0x9e0000000), (0x8c0000000, 0x120000000)]
    reserved = [('tail@a40000000', [(0xa40000000, 0x100000)], 'okay')]
    ranges = conv(run_case(lib, address, fdt(split + low, 12, reserved, [(0xa80000000, 0x200000)])))
    assert [(start, end) for start, end in ranges if start >= TAIL] == [
        (TAIL, 0xa40000000), (0xa40100000, 0xa80000000), (0xa80200000, END_12G),
    ]
    assert not any(start <= 0xd0000000 < end for start, end in ranges)

    fallback = conv(fixture['run_fallback'](lib))
    assert fallback[-1][1] == TAIL
    assert (0x880000000, 0x8b9000000) in fallback
    full_first_bank = [low[0], (0x880000000, 0x40000000)]
    for ddr, limit in ((8, TAIL), (12, END_12G)):
        dynamic = conv(run_case(lib, address, fdt(split + full_first_bank, ddr)))
        assert dynamic[-1][1] == limit
        for mode, published in (('static', fallback), ('dynamic', dynamic)):
            assert not any(start < 0x8c0000000 and end > 0x8b9000000 for start, end in published), (
                f'{ddr} GiB {mode} map publishes the hardware fault region as conventional RAM')
    print('PASS: 8/12 GiB full first bank without FDT reservations excludes 0x8b9000000..0x8c0000000')
    invalid = (
        fdt(low + high, 12, initrd=(0, 0)),
        fdt(low + high, 12, [('unresolved', [], 'okay')]),
        fdt(low + high + [(TAIL, 0x100000)], 12),
        fdt(low + [(0x8c0000000, 0x40000000), (0x910000000, 0x1f0000000)], 12),
        fdt(low + [(0x8c0000000, 0x340001000)], 12),
        fdt(low + high, 12, memreserve=[(TAIL + index * 0x2000, 0x1000) for index in range(115)]),
    )
    for blob in invalid:
        assert conv(run_case(lib, address, fdt(low + high, 12)))[-1][1] == END_12G
        out = (fixture['Descriptor'] * 128)()
        count = ctypes.c_uint8()
        assert lib.run_prepare_at(ctypes.c_uint64(address), blob, len(blob), out, ctypes.byref(count)) == 0
        assert conv(out[:count.value]) == fallback
    print('PASS: UEFI 8/16 GiB cap at 0xa00000000, 12 GiB split banks and reservations at 0xb00000000, static fallback')
    return fixture


def compile_shared(work, name, source, headers):
    path = work / f'{name}.c'
    library = work / f'{name}.so'
    path.write_text(source)
    run(os.environ.get('CC', 'cc'), '-Wall', '-Wextra', '-Werror', '-shared', '-fPIC',
        '-I', headers, path, '-o', library)
    return ctypes.CDLL(str(library))


def check_darwinboot(core, device, work, fdt_fixture):
    driver = core / PATCH['DARWIN_BOOT']
    tests = driver.parent.parent / 'Test'
    source = (driver / 'DarwinBoot.c').read_text()
    parser = source.split('STATIC\nBOOLEAN\nAdtNode (', 1)[1].split('STATIC\nBOOLEAN\nValidTrustCaches', 1)[0]
    host = (tests / 'test-adt-window.py').read_text().split("preamble = '''\n", 1)[1].split("'''", 1)[0]
    lib = compile_shared(work, 'adt', host + 'STATIC\nBOOLEAN\nAdtNode (' + parser + '''
int parse(const UINT8 *tree, UINTN size, UINT64 *legacy, UINT64 *maximum) {
  UINTN at = 0, ramdisk = MAX_UINTN, trust = MAX_UINTN, addon = MAX_UINTN, policy = MAX_UINTN;
  UINTN excluded = MAX_UINTN, capacity = 0, inputs = MAX_UINTN;
  BOOLEAN packed = FALSE;
  *legacy = *maximum = 0;
  return AdtNode(tree, size, &at, 0, 3, &ramdisk, &trust, &addon, &policy,
                 legacy, maximum, &packed, &excluded, &capacity, &inputs) && at == size;
}
''', driver)
    u64 = ctypes.c_uint64
    lib.parse.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(u64), ctypes.POINTER(u64)]

    def parse(tree):
        legacy, maximum = u64(), u64()
        ok = lib.parse(tree, len(tree), ctypes.byref(legacy), ctypes.byref(maximum))
        return bool(ok), legacy.value, maximum.value

    sys.path.insert(0, str(core / 'scripts'))
    from unixnu.devicetree import Error, generate, node

    def tree(*properties):
        return node('device-tree', children=[node('chosen', properties)])

    legacy = ('darwinboot-memory-size', struct.pack('<Q', SIX))
    maximum = ('darwinboot-memory-max-size', struct.pack('<Q', TEN))
    table = ('darwinboot-memory-excluded', bytes(64 * 16))
    assert parse(tree(legacy)) == (True, SIX, 0)
    assert parse(tree(maximum, legacy, table)) == (True, SIX, TEN)
    assert parse(tree(legacy, table, (maximum[0], legacy[1]))) == (True, SIX, SIX)
    for invalid in (0, SIX - 0x200000, SIX + 0x1000, TEN + 0x200000):
        assert not parse(tree(legacy, table, (maximum[0], struct.pack('<Q', invalid))))[0]
    for properties in ((legacy, maximum), (maximum, table), (legacy, table, maximum, maximum),
                       (legacy, table, (maximum[0], bytes(4))), (legacy, (table[0], bytes(8)), maximum)):
        assert not parse(tree(*properties))[0]
    assert not parse(node('device-tree', [maximum], [node('chosen', [legacy, table])]))[0]

    script = work / 'host-payload-fdt.py'
    shutil.copyfile(fdt_fixture['__file__'], script)
    replace_fixture(script, "    begin_node('memory')", r'''    prop('compatible', b'xiaomi,sheng\x00')
    prop('model', b'sheng\x00')
    begin_node('cpus')
    prop('#address-cells', struct.pack('>I', 1))
    prop('#size-cells', struct.pack('>I', 0))
    prop('timebase-frequency', struct.pack('>I', 24000000))
    begin_node('cpu@0')
    prop('compatible', b'arm,arm-v8\x00')
    prop('reg', struct.pack('>I', 0))
    end_node()
    end_node()
    begin_node('memory')''')
    dtb = work / 'hardware.dtb'
    dtb.write_bytes(runpy.run_path(str(script))['build_fdt'](
        [(0x80000000, 0x80000000)], [], [], 0xaa000000, 0xaeb00000))
    board = load_toml((device / 'board.toml').read_text())
    override = board['os_overrides']['macos-27.3-26C5035r']['payload']
    options = override['adt']
    payload = {'payload': {'adt': options}}
    assert 'log-bluetooth=3' not in override['kernel_args']
    assert parse(generate(dtb, payload)) == (True, SIX, TEN)
    for invalid in (0, SIX - 0x200000, SIX + 0x1000, TEN + 0x200000):
        try:
            generate(dtb, {'payload': {'adt': dict(options, owned_memory_max_size=invalid)}})
        except Error:
            continue
        raise AssertionError(f'ADT generator accepted {invalid:#x} as the maximum')

    host = (tests / 'test-memory-window.py').read_text().split(".write_text('''\n", 1)[1].split("'''", 1)[0]
    lib = compile_shared(work, 'window', host + '''
UINT64 expand(const void *map, size_t size, size_t stride, UINT64 base_head, UINT64 head, size_t capacity) {
  UINT8 table[64 * 16];
  UINT64 usable;
  return DarwinShengExpandedStart(map, size, stride, 0x200000, 0x4000,
                                  base_head, 0x180000000, head, 0x280000000,
                                  table, capacity, UINT64_MAX, 0, &usable);
}
UINT64 outside_low(const void *map, size_t size, size_t stride, UINT64 base, UINT64 window) {
  UINT8 table[16];
  UINT64 bytes;
  DarwinShengOutsideRanges(map, size, stride, base, window, TRUE, table, 1, &bytes);
  return bytes;
}
''', driver)
    lib.expand.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_size_t, u64, u64, ctypes.c_size_t]
    lib.expand.restype = u64
    lib.outside_low.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_size_t, u64, u64]
    lib.outside_low.restype = u64

    def pack(ranges):
        return b''.join(struct.pack('<I4xQQQQ8x', kind, base, 0, (end - base) >> 12, 0)
                        for kind, base, end in ranges)

    def expand(ranges, base_head=0x08000000, head=0x0c000000, capacity=64):
        descriptors = pack(ranges)
        return lib.expand(descriptors, len(descriptors), 48, base_head, head, capacity)

    eight = [(7, 0x90000000, 0xc0000000), (7, 0x880000000, 0x8b9000000), (7, 0x8c0000000, TAIL)]
    twelve = eight + [(7, TAIL, END_12G)]
    assert expand(eight) == 0
    assert expand(twelve) == 0x880004000
    assert expand(eight + [(2, TAIL, END_12G)]) == 0
    assert expand(eight + [(7, TAIL, TAIL + 0x100000)]) == 0
    assert expand(twelve, head=0x39000000) == 0
    assert expand(eight + [(7, TAIL, TAIL + 0x20000000), (7, TAIL + 0x30000000, END_12G)], capacity=1) == 0
    for ranges, base, size in ((eight, 0x880004000, SIX), (twelve, 0x880004000, TEN), (twelve, 0x8c0004000, SIX)):
        descriptors = pack(ranges)
        assert lib.outside_low(descriptors, len(descriptors), 48, base, size) == 0x30000000
    print('PASS: schema-2 ADT and DarwinBoot C parser, 8 GiB keeps 6 GiB, 12 GiB selects 10 GiB, invalid maxima and unusable windows rejected')


def check_xnu(core, source=None):
    patch = core / PATCH['XNU_PATCH']
    result = run('git', 'apply', '--numstat', patch, cwd=DEVICE, text=True, capture_output=True)
    assert result.stdout.splitlines() == [
        '5\t0\tosfmk/arm/pmap/pmap.h', '1\t0\tosfmk/arm64/genassym.c', '12\t2\tosfmk/arm64/start.s',
    ], result.stdout
    text = patch.read_text()
    for expected in (
        '+#elif !defined(APPLE_ARM64_ARCH_FAMILY) && !__ARM_16K_PG__\n+/* Native 4 KiB:',
        '+#define BOOTSTRAP_TABLE_SIZE (ARM_PGBYTES * 24)',
        '+\tDECLARE("BOOTSTRAP_TABLE_BYTES", BOOTSTRAP_TABLE_SIZE);',
        '+\tmov\t\tx2, #(BOOTSTRAP_TABLE_BYTES / ARM_PGBYTES)',
        '+\tlsl\t\tx2, x2, #(ARM_PGSHIFT - TTE_SHIFT)',
        '+\tadd $6, x25, #(BOOTSTRAP_TABLE_BYTES >> 12), lsl #12\n+\tcmp $4, $6\n+\tb.hs Lbootstrap_tables_exhausted',
        '+Lbootstrap_tables_exhausted:',
    ):
        assert text.count(expected) == 1, expected
    if source:
        env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(source.resolve().parent))
        run('git', 'apply', '--check', patch, cwd=source, env=env)
    print('PASS: XNU patch hunks, 24 pages, shared byte constant, full clearing and allocation limit')


def check_wifi(device, work):
    text = (device / PATCH['NATIVE_UFS']).read_text()
    prefix = '      constexpr uint32_t expectedPages'
    suffix = '    }\n    native_ufs_extra_stream = 0x80000000U | extraReport[0];'
    assert text.count(prefix) == text.count(suffix) == 1
    block = prefix + text.split(prefix, 1)[1].split(suffix, 1)[0]
    block, removed = re.subn(r'      +for \(uint64_t off = 0;.*\n.*__asm__ volatile[^\n]*\n', '', block)
    assert removed == 1
    block, removed = re.subn(r'__asm__ volatile \("dsb sy" ::: "memory"\);', '(void)0;', block)
    assert removed == 1
    source = work / 'wifi.cpp'
    source.write_text(r'''
#include <cassert>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstring>

constexpr uint32_t kExtraIova = 0x10000000, kExtraBlocks = 64, kBlock = 2U << 20;
constexpr uint64_t bpa = 0xa80000000;
constexpr uintptr_t cb = 0x1000;
unsigned errorMode, logs, iova;
uint32_t native_ufs_extra_atos[8], native_ufs_extra_bytes, native_ufs_extra_iova;
uint8_t storage, *bva = &storage, *native_ufs_extra_va;
bool native_ufs_extra_uncached;
int kernel_task, kIOMapAnywhere, kIOMapWriteCombineCache;
char diagnostic[200];

struct IOMemoryMap { uintptr_t getVirtualAddress() const { return 0; } };
struct Buffer {
  uint8_t *getBytesNoCopy() const { return bva; }
  IOMemoryMap *createMappingInTask(int, int, int) const { return nullptr; }
} pool, *buffer = &pool;

uint32_t read32(uintptr_t base, unsigned offset) {
  assert(base == cb);
  bool last = iova == kExtraIova + kExtraBlocks * kBlock - 4096;
  if (offset == 0x8f0) return last && errorMode == 1;
  uint64_t pa = bpa + (iova - kExtraIova) + (last && errorMode == 3 ? 4096 : 0);
  if (offset == 0x50) return static_cast<uint32_t>(pa) | (last && errorMode == 2);
  assert(offset == 0x54);
  return static_cast<uint32_t>(pa >> 32);
}

void write32(uintptr_t base, unsigned offset, uint32_t value) {
  assert(base == cb);
  if (offset == 0x800) { iova = value; return; }
  assert(offset == 0x804 && value == 0);
}

void IOLog(const char *format, ...) {
  va_list args;
  va_start(args, format);
  vsnprintf(diagnostic, sizeof(diagnostic), format, args);
  va_end(args);
  ++logs;
}

void qualify() {
''' + block + r'''
}

int main() {
  qualify();
  assert(native_ufs_extra_atos[0] == 32768 && native_ufs_extra_atos[3] == 0);
  assert(native_ufs_extra_va == bva && native_ufs_extra_bytes == 128U << 20 && native_ufs_extra_iova == kExtraIova);
  assert(!logs);
  for (errorMode = 1; errorMode <= 3; errorMode++) {
    native_ufs_extra_va = nullptr;
    native_ufs_extra_bytes = native_ufs_extra_iova = 0;
    qualify();
    assert(!native_ufs_extra_va && !native_ufs_extra_bytes && !native_ufs_extra_iova);
    assert(native_ufs_extra_atos[0] == (errorMode == 1 ? 32767U : 32768U));
    assert(native_ufs_extra_atos[1] == (errorMode == 2) && native_ufs_extra_atos[2] == (errorMode == 3));
    assert(logs == errorMode);
    assert(strstr(diagnostic, "iova=17fff000 expected-pa=a87fff000"));
    assert(strstr(diagnostic, errorMode == 3 ? "actual-pa=a88000000" : "actual-pa=ffffffffffffffff"));
  }
}
''')
    binary = work / 'wifi'
    run(os.environ.get('CXX', 'c++'), '-std=c++17', '-Wall', '-Wextra', '-Werror', source, '-o', binary)
    run(binary)
    print('PASS: Wi-Fi publishes after 32768 translations, refuses timeout, fault and wrong PA on the last page')


def check_cn_package(work):
    def make_boot(destination, shim, fd, dtbs, ramdisk, os_version, ramdisk_address):
        kernel = gzip.compress(shim + fd, mtime=0) + dtbs
        header = struct.pack('<8s10I', b'ANDROID!', len(kernel), 0x8000, len(ramdisk), ramdisk_address,
                             0, 0, 0x1e00000, 4096, 0, os_version)
        destination.write_bytes(header.ljust(4096, b'\0') + kernel + bytes(-len(kernel) % 4096) +
                                ramdisk + bytes(-len(ramdisk) % 4096))

    fdt = struct.pack('>II32x', 0xd00dfeed, 40)
    shim = bytearray(192)
    shim[56:60] = b'ARMd'
    original = bytearray(3 << 20)
    original[40:44] = b'_FVH'
    current = original.copy()
    current[-4:] = b'NEW!'
    donor, standard, fd, output = (work / name for name in ('donor.img', 'boot.img', 'sheng.fd', 'boot-cn12g.img'))
    cn = fdt * 8
    payload = b'UNXNFAT1' + bytes(4096)
    make_boot(donor, shim, original, cn, b'old boot data', 0x220001a8, 0x2000000)
    make_boot(standard, shim + bytes(16), current, fdt, payload, 0, 0x1000000)
    fd.write_bytes(current)
    pin = hashlib.sha256(donor.read_bytes()).hexdigest()
    command = (sys.executable, DEVICE / 'scripts/package-sheng-cn-boot.py', standard, donor, fd, output,
               '--donor-sha256', pin, '--max-bytes', '202375168')
    run(*command)
    image = output.read_bytes()
    kernel_bytes, _, payload_bytes, load = struct.unpack_from('<4I', image, 8)
    assert load == 0x2000000 and struct.unpack_from('<I', image, 44)[0] == 0x220001a8
    kernel = image[4096:4096 + kernel_bytes]
    assert kernel.endswith(cn) and gzip.decompress(kernel[:-len(cn)]) == shim + current
    ramdisk_at = 4096 + kernel_bytes + (-kernel_bytes % 4096)
    assert image[ramdisk_at:ramdisk_at + payload_bytes] == payload
    digest = hashlib.sha1(kernel + struct.pack('<I', len(kernel)) + payload + struct.pack('<I', len(payload)) + bytes(4))
    assert image[576:608] == digest.digest() + bytes(12)
    result = subprocess.run((*command[:-1], '8192'), text=True, capture_output=True)
    assert result.returncode == 1 and 'exceeds' in result.stderr and output.read_bytes() == image
    fd.write_bytes(original)
    result = subprocess.run(command, text=True, capture_output=True)
    assert result.returncode == 1 and 'different builds' in result.stderr and output.read_bytes() == image
    print('PASS: CN boot keeps donor shim, eight DTBs and header, uses current FD/payload, rejects oversize and a mismatched FD')


def check_package_entry(core, source, work):
    for path in (source / 'scripts/unixnu').glob('*.py'):
        destination = core / 'scripts/unixnu' / path.name
        if not destination.exists():
            shutil.copyfile(path, destination)
    shutil.copytree(source / 'profiles/os', core / 'profiles/os')
    device = work / 'package-device'
    copy_paths(DEVICE, device, ['board.toml', 'scripts/package.sh'])
    (core / 'unixnu').write_text('print("release entry reached")\n')
    tools = work / 'package-tools'
    tools.mkdir()
    python = sys.executable if sys.version_info >= (3, 11) else shutil.which('python3.11')
    assert python, 'Packaging entry check needs Python 3.11+, like unixnu release'
    (tools / 'python3').symlink_to(python)
    env = dict(os.environ, PATH=str(tools) + os.pathsep + os.environ['PATH'], PYTHONDONTWRITEBYTECODE='1')
    command = ('bash', device / 'scripts/package.sh', '--os', 'macos-27', '--no-deps')
    result = subprocess.run(command, env=env, text=True, capture_output=True)
    assert result.returncode == 0 and 'release entry reached' in result.stdout, result.stderr
    for name, marker in (
        ('scripts/unixnu/devicetree.py', 'darwinboot-memory-max-size'),
        (str(PATCH['DARWIN_BOOT'] / 'DarwinBoot.c'), 'darwinboot-memory-max-size'),
    ):
        path = core / name
        original = path.read_text()
        path.write_text(original.replace(marker, 'unsupported-memory-maximum'))
        result = subprocess.run(command, env=env, text=True, capture_output=True)
        assert result.returncode != 0 and 'apply-12g-ram-patches.py' in result.stderr, result.stderr
        assert name in result.stderr and 'release entry reached' not in result.stdout
        result = subprocess.run((*command[:2], '--os', '27', '--no-deps'), env=env, text=True, capture_output=True)
        assert result.returncode == 0 and 'release entry reached' in result.stdout, result.stderr
        path.write_text(original)
    print('PASS: package.sh rejects missing ADT or DarwinBoot maximum support before release; patched macOS and iPadOS proceed')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--uefi', type=Path, default=DEVICE.parent / 'uefi-sheng')
    parser.add_argument('--unixnu', type=Path, default=DEVICE.parent / 'UniXNU')
    parser.add_argument('--device', type=Path, default=DEVICE)
    parser.add_argument('--xnu-source', type=Path, help='optional clean Apple XNU source for git apply --check')
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix='sheng-12g-host-') as temporary:
        work = Path(temporary)
        uefi, core, device = (work / name for name in ('uefi-sheng', 'UniXNU', 'device'))
        memory_map = PATCH['MEMORY_MAP']
        copy_paths(args.uefi, uefi, [memory_map / path for path in (
            'MemoryMapLib.c', 'MemoryMapLib.inf', 'ShengMemoryMap.h', 'Test/test_memory_map.py',
        )])
        copy_paths(args.unixnu, core, [PATCH['XNU_PATCH'], *(
            f'scripts/unixnu/{name}.py' for name in ('payload', 'devicetree', 'util')
        )])
        darwin = Path('drivers/DarwinBoot')
        gitlink = subprocess.check_output(('git', '-C', args.unixnu, 'rev-parse', f'HEAD:{darwin}'), text=True).strip()
        copy_darwinboot(args.unixnu / darwin, core / darwin, gitlink)
        copy_paths(args.device, device, ['board.toml', PATCH['NATIVE_UFS']])
        command = (sys.executable, APPLY, '--uefi', uefi, '--unixnu', core, '--device', device)
        run(*command)
        files = [path for path in work.rglob('*') if path.is_file()]
        patched = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files}
        run(*command)
        assert patched == {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files}
        path = core / PATCH['DARWIN_BOOT'] / 'WindowSize.h'
        replace_fixture(path, 'maximum <= 0x280000000ULL', 'maximum <= 0x290000000ULL')
        broken = subprocess.run(command, text=True, capture_output=True)
        assert broken.returncode != 0 and 'AssertionError:' in broken.stderr and 'WindowSize.h' in broken.stderr
        path.write_bytes(patched[path][0])
        print('PASS: patch idempotence and rejection of an altered source anchor')
        fixture = check_uefi(uefi, work)
        check_darwinboot(core, device, work, fixture)
        check_xnu(core, args.xnu_source)
        check_wifi(device, work)
        check_cn_package(work)
        check_package_entry(core, args.unixnu, work)


if __name__ == '__main__':
    main()
