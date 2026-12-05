#!/usr/bin/env python3
"""Apply the sheng RAM changes to disposable build checkouts."""

import argparse
from pathlib import Path
from textwrap import indent

MEMORY_MAP = Path('Platforms/Xiaomi/shengPkg/Library/MemoryMapLib')
DARWIN_BOOT = Path('drivers/DarwinBoot/DarwinBootPkg/Driver')
XNU_PATCH = Path('patches/xnu-12377/native-4k-bootstrap-capacity.patch')
NATIVE_UFS = Path('drivers/ShengUfs/NativeUfs.cpp')


def edit(files, path, before, after):
    text = files[path] if path in files else path.read_text()
    if text.count(after) == 1:
        assert text.count(before) == after.count(before), f'{path}: ambiguous patched anchor {before!r}'
        return
    assert text.count(before) == 1, f'{path}: expected one match for {before!r}'
    files[path] = text.replace(before, after, 1)


def patch_uefi(files, root):
    path = root / MEMORY_MAP / 'MemoryMapLib.c'
    text = path.read_text()
    for bank in (
        '{"DRAM bank 1 low", 0x880000000, 0x39000000,',
        '{"DRAM bank 1 high", 0x8C0000000, 0x140000000,',
    ):
        assert text.count(bank) == 1, f'{path}: unexpected static bank: {bank}'
    edit(files, root / MEMORY_MAP / 'MemoryMapLib.inf', '  BaseMemoryLib\n  FdtLib',
         '  BaseMemoryLib\n  DebugLib\n  FdtLib')
    edit(files, path, '#include <Library/FdtLib.h>',
         '#include <Library/DebugLib.h>\n#include <Library/FdtLib.h>')
    edit(files, path,
         '  // These corrections are qualified against 8/12/16 GiB sheng layouts (with Conv RAM capped at 0xa00000000).\n',
         '  // The dynamic map must validate before any tail RAM can be published.\n')
    edit(files, path, '  if ((DdrSize != 8 && DdrSize != 12 && DdrSize != 16) ||',
         '  DEBUG ((DEBUG_INFO, "sheng RAM: ABL ddr_size=%u\\n", DdrSize));\n'
         '  if ((DdrSize != 8 && DdrSize != 12 && DdrSize != 16) ||')
    edit(files, path, '  BOOLEAN HasHighBank = FALSE;\n', '  // Reject overlapping or out-of-envelope ABL banks.\n')
    edit(files, path,
         '    if (Base <= 0x8c0000000ULL && End >= 0xa00000000ULL) { HasHighBank = TRUE; }',
         '    DEBUG ((DEBUG_INFO, "sheng RAM: ABL reg 0x%lx..0x%lx\\n", Base, End));')
    edit(files, path, '''  if (!HasHighBank) { return; }
  for (INT32 Node = FdtFirstSubnode (Fdt, Res); Node >= 0; Node = FdtNextSubnode (Fdt, Node)) {
    if (ShengEnabled (Fdt, Node) && !ShengRanges (Fdt, Node, Reserved, &ReservedCount)) { return; }
  }''', r'''  // Sort and coalesce adjacent banks before checking coverage or rounding free ranges.
  for (UINTN I = 1; I < FreeCount; I++) {
    SHENG_RAM_RANGE Range = Free[I];
    UINTN J = I;
    for (; J > 0 && Free[J - 1].Base > Range.Base; J--) { Free[J] = Free[J - 1]; }
    Free[J] = Range;
  }
  UINTN Merged = 0;
  BOOLEAN CoversHighBank = FALSE;
  for (UINTN I = 0; I < FreeCount; I++) {
    if (Merged != 0 && Free[Merged - 1].End == Free[I].Base) {
      Free[Merged - 1].End = Free[I].End;
    } else {
      Free[Merged++] = Free[I];
    }
    if (Free[Merged - 1].Base <= 0x8c0000000ULL && Free[Merged - 1].End >= 0xa00000000ULL &&
        Free[Merged - 1].Base >= 0x880000000ULL) { CoversHighBank = TRUE; }
  }
  if (!CoversHighBank) { return; }
  FreeCount = Merged;
  if (DdrSize == 12 && FdtGetProp (Fdt, Res, "ranges", &Length) != NULL && Length != 0) { return; }
  INT32 Node;
  for (Node = FdtFirstSubnode (Fdt, Res); Node >= 0; Node = FdtNextSubnode (Fdt, Node)) {
    if (!ShengEnabled (Fdt, Node)) { continue; }
    UINTN Previous = ReservedCount;
    if (!ShengRanges (Fdt, Node, Reserved, &ReservedCount)) { return; }
    if (DdrSize == 12 && ReservedCount == Previous && FdtGetProp (Fdt, Node, "size", &Length) != NULL) {
      DEBUG ((DEBUG_WARN, "sheng RAM: unresolved dynamic reservation\\n"));
      return;
    }
  }
  if (DdrSize == 12 && Node != -FDT_ERR_NOTFOUND) { return; }''')
    edit(files, path, '''  if (Total < 40 || Total > SIZE_4MB || Offset < 40 || (Offset & 7)) { return; }
  while (Offset <= Total && Total - Offset >= 16) {''', '''  UINT32 Structure = Fdt32ToCpu (ReadUnaligned32 ((CONST UINT8 *)Fdt + 8));
  if (Total < 40 || Total > SIZE_4MB || Offset < 40 || (Offset & 7) ||
      Structure > Total || Offset >= Structure) { return; }
  while (Offset <= Structure && Structure - Offset >= 16) {''')
    edit(files, path, '''  if (!ShengCut (Free, &FreeCount, (SHENG_RAM_RANGE){0xd0000000, 0xd0010000}) ||
      (UINT64)(UINTN)Fdt > MAX_UINT64 - Total - SHENG_PAGE_MASK) { return; }''', '''  if (!ShengCut (Free, &FreeCount, (SHENG_RAM_RANGE){0x8b9000000ULL, 0x8c0000000ULL}) ||
      !ShengCut (Free, &FreeCount, (SHENG_RAM_RANGE){0xd0000000, 0xd0010000}) ||
      (UINT64)(UINTN)Fdt > MAX_UINT64 - Total - SHENG_PAGE_MASK) { return; }''')
    edit(files, path,
         '    Inputs[I].Base &= ~SHENG_PAGE_MASK;',
         '    DEBUG ((DEBUG_INFO, "sheng RAM: ABL input %u 0x%lx..0x%lx\\n", '
         '(UINT32)I, Inputs[I].Base, Inputs[I].End));\n    Inputs[I].Base &= ~SHENG_PAGE_MASK;')
    edit(files, path, '''  for (UINTN I = 0; I < FreeCount; I++) {
    UINT64 Base = (Free[I].Base + 0xfff) & ~0xfffULL;
    UINT64 End = MIN (Free[I].End, 0xa00000000ULL) & ~0xfffULL;''', '''  UINT64 FragmentLimit = DdrSize == 12 ? 0xb00000000ULL : 0xa00000000ULL;
  UINTN FirstFragment = Count;
  for (UINTN I = 0; I < FreeCount; I++) {
    UINT64 Base = (Free[I].Base + 0xfff) & ~0xfffULL;
    UINT64 End = MIN (Free[I].End, FragmentLimit) & ~0xfffULL;''')
    edit(files, path, '  mPreparedCount = Count;', r'''  mPreparedCount = Count;
  DEBUG ((DEBUG_INFO, "sheng RAM: dynamic map selected, fragment limit 0x%lx\n", FragmentLimit));
  for (UINTN I = FirstFragment; I < Count; I++) {
    DEBUG ((DEBUG_INFO, "sheng RAM: free fragment 0x%lx + 0x%lx\n",
      mPrepared[I].Address, mPrepared[I].Length));
  }''')
    edit(files, path, '  // Pass Data', r'''  if (mPreparedCount == 0) {
    DEBUG ((DEBUG_WARN, "sheng RAM: static map selected, no ABL-derived fragments\n"));
  }
  // Pass Data''')


def patch_payload(files, root):
    path = root / 'scripts/unixnu/devicetree.py'
    edit(files, path, "        chosen.append(('darwinboot-memory-excluded', bytes(16 * slots)))", '''
        chosen.append(('darwinboot-memory-excluded', bytes(16 * slots)))
    if 'owned_memory_max_size' in options:
        if not options.get('owned_memory_size') or not options.get('owned_memory_excluded_ranges'):
            raise Error('Owned memory maximum requires a base size and excluded ranges')
        maximum = int(str(options['owned_memory_max_size']), 0)
        if not size <= maximum <= 0x280000000 or maximum % 0x200000:
            raise Error('Owned memory maximum must be between the base size and 10 GiB in 2 MiB steps')
        chosen.append(('darwinboot-memory-max-size', struct.pack('<Q', maximum)))'''.lstrip('\n'))
    path = root / 'scripts/unixnu/payload.py'
    edit(files, path, "    else:\n        command = ['python3', ctx.tree / adt['tool'], '--output', payloads / 'kernel.macho.adt',",
         "    else:\n        if 'owned_memory_max_size' in adt:\n"
         "            raise Error('Owned memory maximum requires a schema-2 device tree')\n"
         "        command = ['python3', ctx.tree / adt['tool'], '--output', payloads / 'kernel.macho.adt',")


def patch_darwinboot(files, root):
    driver = root / DARWIN_BOOT
    edit(files, driver / 'WindowSize.h',
         '  return size >= 0x10000000ULL && size <= 0x200000000ULL && !(size & 0x1fffffULL);\n}\n#endif',
         '''  return size >= 0x10000000ULL && size <= 0x200000000ULL && !(size & 0x1fffffULL);
}

static inline int DarwinWindowMaxValid(unsigned long long base, unsigned long long maximum, int excluded) {
  return excluded && DarwinWindowSizeValid(base) && maximum >= base &&
    maximum <= 0x280000000ULL && !(maximum & 0x1fffffULL);
}
#endif''')
    path = driver / 'DarwinBoot.c'
    edit(files, path, 'UINT64 *WindowSize, BOOLEAN *KeepPacked', 'UINT64 *WindowSize, UINT64 *MaxWindowSize, BOOLEAN *KeepPacked')
    edit(files, path, '  UINTN  MemoryCandidate;', '  UINTN  MemoryCandidate;\n  UINTN  MaxMemoryCandidate;')
    edit(files, path, '  MemoryCandidate = MAX_UINTN;', '  MemoryCandidate = MAX_UINTN;\n  MaxMemoryCandidate = MAX_UINTN;')
    edit(files, path, '    // The table the loader fills with the ranges of the window', '''    if (AsciiStrCmp ((CONST CHAR8 *)(Data + *Offset - 36), "darwinboot-memory-max-size") == 0) {
      if ((MaxMemoryCandidate != MAX_UINTN) || (Length != 8)) { return FALSE; }
      MaxMemoryCandidate = *Offset;
    }
    // The table the loader fills with the ranges of the window''')
    edit(files, path, '  if (InputsCandidate != MAX_UINTN) {', '''  if (MaxMemoryCandidate != MAX_UINTN) {
    if ((Path != 1) || (*MaxWindowSize != 0) ||
        !DarwinWindowMaxValid (MemoryCandidate == MAX_UINTN ? 0 : *WindowSize,
                               U64 (Data + MaxMemoryCandidate), ExcludedCandidate != MAX_UINTN)) { return FALSE; }
    *MaxWindowSize = U64 (Data + MaxMemoryCandidate);
  }
  if (InputsCandidate != MAX_UINTN) {''')
    edit(files, path, 'PolicyOffset, WindowSize, KeepPacked,', 'PolicyOffset, WindowSize, MaxWindowSize, KeepPacked,')
    edit(files, path, '&PolicyOffset, &WindowSize, &KeepPacked,', '&PolicyOffset, &WindowSize, &MaxWindowSize, &KeepPacked,')
    edit(files, path, '  UINT64                          WindowSize;',
         '  UINT64                          WindowSize;\n  UINT64                          MaxWindowSize;')
    edit(files, path, '  WindowSize = 0;', '  WindowSize = 0;\n  MaxWindowSize = 0;')
    edit(files, path, '  if (Kernel.Base > MAX_UINT64 - WindowSize) { Status = EFI_LOAD_ERROR; goto Fail; }', '''
  if (Kernel.Base > MAX_UINT64 - WindowSize ||
      (MaxWindowSize != 0 && Kernel.Base > MAX_UINT64 - MaxWindowSize)) { Status = EFI_LOAD_ERROR; goto Fail; }'''.lstrip('\n'))
    window = driver / 'MemoryWindow.h'
    edit(files, window, '  return Count;\n}\n\n#endif', '''  return Count;
}

// The opt-in sheng window must start in the first high bank and actually cover
// conventional tail DRAM. Compare against the best legacy window, accounting
// for excluded-table coalescing and the extra bootstrap reserve.
STATIC
UINT64
DarwinShengExpandedStart (
  CONST VOID *Map, UINTN MapSize, UINTN Stride, UINT64 Block, UINT64 Offset,
  UINT64 BaseHead, UINT64 BaseSize, UINT64 Head, UINT64 Size,
  UINT8 *ExcludedTable, UINTN ExcludedCapacity, UINT64 SkipUsable, UINT64 SkipAddress,
  UINT64 *Usable
  )
{
  UINT64 Baseline;
  UINT64 Legacy = DarwinWindowStart (Map, MapSize, Stride, Block, Offset, BaseHead, BaseSize,
                                     MAX_UINT64, 0, &Baseline);
  if (Legacy < 0x880000000ULL || Size <= BaseSize) { return 0; }
  for (;;) {
    UINT64 Candidate = DarwinWindowStart (Map, MapSize, Stride, Block, Offset, Head, Size,
                                          SkipUsable, SkipAddress, Usable);
    if (Candidate == 0 || *Usable <= Baseline + (Head - BaseHead)) { return 0; }
    SkipUsable = *Usable;
    SkipAddress = Candidate;
    if (Candidate < 0x880000000ULL || Candidate >= 0x8c0000000ULL ||
        Candidate + Size <= 0xa00000000ULL) { continue; }
    BOOLEAN Tail = FALSE;
    for (UINTN Index = 0; Index + Stride <= MapSize; Index += Stride) {
      UINT64 Start, End;
      if (DarwinDescriptorRange ((CONST EFI_MEMORY_DESCRIPTOR *)((CONST UINT8 *)Map + Index),
                                 TRUE, &Start, &End) &&
          End > 0xa00000000ULL && Start < Candidate + Size) {
        Tail = TRUE;
        break;
      }
    }
    if (!Tail) { continue; }
    UINT64 Excluded;
    DarwinWindowExclusions (Map, MapSize, Stride, Candidate, Size, ExcludedTable, ExcludedCapacity, &Excluded);
    if (Size - Excluded > Baseline + (Head - BaseHead)) { return Candidate; }
  }
}

// High fragments can consume outside slots or stretch XNU's 4 GiB adoption
// envelope beyond its limit. For this sheng layout publish its low bank alone.
STATIC
UINTN
DarwinShengOutsideRanges (
  CONST VOID *Map, UINTN MapSize, UINTN Stride, UINT64 Base, UINT64 Size, BOOLEAN Adaptive,
  UINT8 *Table, UINTN Capacity, UINT64 *Bytes
  )
{
  if (Adaptive && Base >= 0x880000000ULL) {
    Base = 0x100000000ULL;
    Size = MAX_UINT64 - Base;
  }
  return DarwinOutsideRanges (Map, MapSize, Stride, Base, Size, 0x10000ULL, 0x100000ULL, Table, Capacity, Bytes);
}

#endif''')
    edit(files, path,
         'AllocateSpan (KERNEL *Kernel, UINT64 WindowSize, UINT64 HeadSize, EFI_PHYSICAL_ADDRESS *Address)',
         '''AllocateSpan (KERNEL *Kernel, UINT64 WindowSize, UINT64 HeadSize, UINT64 BaseSize, UINT64 BaseHead,
              UINT8 *ExcludedTable, UINTN ExcludedCapacity, EFI_PHYSICAL_ADDRESS *Address)''')
    edit(files, path, '''    Candidate = DarwinWindowStart (Map, Size, Stride, BLOCK_SIZE, Kernel->Base & (BLOCK_SIZE - 1), HeadSize, WindowSize,
                                   SkipUsable, SkipAddress, &Usable);''', '''    if (BaseSize != 0) {
      Candidate = DarwinShengExpandedStart (Map, Size, Stride, BLOCK_SIZE, Kernel->Base & (BLOCK_SIZE - 1),
                                             BaseHead, BaseSize, HeadSize, WindowSize, ExcludedTable, ExcludedCapacity,
                                             SkipUsable, SkipAddress, &Usable);
    } else {
      Candidate = DarwinWindowStart (Map, Size, Stride, BLOCK_SIZE, Kernel->Base & (BLOCK_SIZE - 1), HeadSize, WindowSize,
                                     SkipUsable, SkipAddress, &Usable);
    }''')
    edit(files, path, '  if (EFI_ERROR (Status)) {\n    UnicodeSPrint (Line, sizeof (Line), L"NO WINDOW %lx HEAD %lx",',
         '  if (EFI_ERROR (Status) && BaseSize == 0) {\n'
         '    UnicodeSPrint (Line, sizeof (Line), L"NO WINDOW %lx HEAD %lx",')
    edit(files, path, '    Status = AllocateSpan (&Kernel, WindowSize, HeadSize, &Address);', '''
    Status = EFI_OUT_OF_RESOURCES;
    if (MaxWindowSize > WindowSize) {
      UINT64 MaxHead = ALIGN_VALUE (Layout.Used + DARWIN_WINDOW_RESERVE (MaxWindowSize), EFI_PAGE_SIZE);
      Status = AllocateSpan (&Kernel, MaxWindowSize, MaxHead, WindowSize, HeadSize,
                             (UINT8 *)Tree + ExcludedOffset, ExcludedCapacity, &Address);
      if (!EFI_ERROR (Status)) {
        WindowSize = MaxWindowSize;
        HeadSize = MaxHead;
      }
    }
    if (EFI_ERROR (Status)) {
      Status = AllocateSpan (&Kernel, WindowSize, HeadSize, 0, 0, NULL, 0, &Address);
    }'''.lstrip('\n'))
    for prefix in ('    ', '      '):
        edit(files, path, f'\n{prefix}OutsideCount = DarwinOutsideRanges (Map, MapSize, Stride, Address, WindowSize, SIZE_64KB, SIZE_1MB,',
             f'\n{prefix}OutsideCount = DarwinShengOutsideRanges (Map, MapSize, Stride, Address, WindowSize, MaxWindowSize != 0,')


def patch_xnu(files, root):
    path = root / XNU_PATCH
    marker = 'diff --git a/osfmk/arm/pmap/pmap.h b/osfmk/arm/pmap/pmap.h\n'
    edit(files, path, marker + 'index f9e841f8..0c6ba7c9 100644\n--- a/osfmk/arm/pmap/pmap.h',
         marker + '--- a/osfmk/arm/pmap/pmap.h')
    edit(files, path, '+/* Native 4 KiB: two roots plus up to seven L2 pages per 6 GiB mapping.',
         '+/* Native 4 KiB: two roots plus up to eleven L2 pages per 10 GiB mapping.')
    edit(files, path, '+#define BOOTSTRAP_TABLE_SIZE (ARM_PGBYTES * 16)',
         '+#define BOOTSTRAP_TABLE_SIZE (ARM_PGBYTES * 24)')


def patch_wifi(files, root):
    path = root / NATIVE_UFS
    text = path.read_text()
    begin = '      gExtraSmmu = smmuBase; gExtraCb = cb; gExtraBank = extraReport[0] >> 16;\n'
    end = '\n    }\n    native_ufs_extra_stream = 0x80000000U | extraReport[0];'
    assert text.count(begin) == text.count(end) == 1, f'{path}: expected unique Wi-Fi DMA block'
    block = text.split(begin, 1)[1].split(end, 1)[0]
    publish_anchor = '      // The CPU reaches the buffer through a second mapping'
    atos = r'''      constexpr uint32_t expectedPages = kExtraBlocks * kBlock / 4096;
      uint32_t tested = 0, faults = 0, wrong = 0, failure = 0;
      for (uint64_t iova = kExtraIova; tested < expectedPages; iova += 4096) {
        const uint64_t expected = bpa + (iova - kExtraIova);
        write32 (cb, 0x800, static_cast<uint32_t> (iova)); write32 (cb, 0x804, 0);
        uint32_t spin = 0;
        while ((read32 (cb, 0x8f0) & 1) && ++spin < 100000) { }
        uint64_t actual = ~0ULL;
        const char *error = nullptr;
        if (spin >= 100000) {
          failure = 0xdead0000U | tested;
          error = "timeout (PA unavailable)";
        } else {
          const uint32_t parLo = read32 (cb, 0x50), parHi = read32 (cb, 0x54);
          ++tested;
          if (tested == 1) { native_ufs_extra_atos[4] = parLo; native_ufs_extra_atos[5] = parHi; native_ufs_extra_atos[6] = static_cast<uint32_t> (bpa); native_ufs_extra_atos[7] = static_cast<uint32_t> (bpa >> 32); }
          if (parLo & 1) {
            ++faults;
            error = "fault (PA unavailable)";
          } else {
            actual = ((static_cast<uint64_t> (parHi) << 32) | parLo) & 0x0000fffffffff000ULL;
            if (actual != expected) {
              ++wrong;
              error = "wrong PA";
            }
          }
        }
        if (error) {
          if (!failure) failure = static_cast<uint32_t> (iova);
          IOLog ("NativeUfs: Wi-Fi ATOS %s iova=%llx expected-pa=%llx actual-pa=%llx; DMA pool disabled\n",
                 error, (unsigned long long)iova, (unsigned long long)expected, (unsigned long long)actual);
          break;
        }
      }
      native_ufs_extra_atos[0] = tested; native_ufs_extra_atos[1] = faults;
      native_ufs_extra_atos[2] = wrong; native_ufs_extra_atos[3] = failure;
      if (tested == expectedPages && !faults && !wrong && !failure) {
'''
    finish = '\n      }'
    if block.startswith(atos):
        assert block.count('\n  ' + publish_anchor) == 1 and block.endswith(
            '        native_ufs_extra_iova = kExtraIova;' + finish), f'{path}: Wi-Fi publication anchor changed'
        return
    assert block.startswith('      // Ask the context bank to translate every page'), f'{path}: missing ATOS loop'
    assert block.count('\n' + publish_anchor) == 1 and block.endswith(
        '      native_ufs_extra_iova = kExtraIova;'), f'{path}: Wi-Fi publication anchor changed'
    assert block.count('if (native_ufs_extra_atos[3] == 0) native_ufs_extra_atos[3] = first;') == 1, (
        f'{path}: missing ATOS result anchor')
    publish = block.split('\n' + publish_anchor, 1)[1]
    updated = atos + indent(publish_anchor + publish, '  ') + finish
    edit(files, path, begin + block + end, begin + updated + end)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('uefi', 'unixnu', 'device'):
        parser.add_argument(f'--{name}', type=Path, help=f'path to the {name} build checkout')
    args = parser.parse_args()
    if not any((args.uefi, args.unixnu, args.device)):
        parser.error('provide --uefi, --unixnu or --device')
    if not __debug__:
        parser.error('run with Python assertions enabled')

    files = {}
    if args.uefi:
        patch_uefi(files, args.uefi)
    if args.unixnu:
        patch_payload(files, args.unixnu)
        patch_darwinboot(files, args.unixnu)
        patch_xnu(files, args.unixnu)
    if args.device:
        patch_wifi(files, args.device)
    for path, text in files.items():
        path.write_text(text)
        print(f'Patched {path}')
    if not files:
        print('sheng RAM patches already applied')


if __name__ == '__main__':
    main()
