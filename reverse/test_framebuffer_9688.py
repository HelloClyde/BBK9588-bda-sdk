"""Compiled SDK against original C100/JZ4730 MIPS code, without a device.

Set BBK9688_JZ4730_FIRMWARE to the matching raw C100.bin and
BDA_TOOLCHAIN_PREFIX to an installed mipsel-none-elf- prefix.
No factory bytes are redistributed. LCD/GPIO registers are modeled, not hardware.
"""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import struct
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = 'b18ce485a6ca6a8ea9ef5e3963d5970188ff7a2aeb4a6d4e58fe43625f49e514'

try:
    from elftools.elf.elffile import ELFFile
    from unicorn import Uc, UC_ARCH_MIPS, UC_MODE_MIPS32, UC_MODE_LITTLE_ENDIAN
    from unicorn.mips_const import (
        UC_MIPS_REG_A0, UC_MIPS_REG_A1, UC_MIPS_REG_A2, UC_MIPS_REG_A3,
        UC_MIPS_REG_RA, UC_MIPS_REG_SP, UC_MIPS_REG_V0, UC_MIPS_REG_PC,
    )
    HAVE_MODEL = True
except ImportError:
    HAVE_MODEL = False


@unittest.skipUnless(HAVE_MODEL, 'requires unicorn and pyelftools')
class Framebuffer9688Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        firmware = os.environ.get('BBK9688_JZ4730_FIRMWARE')
        prefix = os.environ.get('BDA_TOOLCHAIN_PREFIX')
        if not firmware or not prefix:
            raise unittest.SkipTest('set BBK9688_JZ4730_FIRMWARE and BDA_TOOLCHAIN_PREFIX')
        cls.raw = Path(firmware).read_bytes()
        if hashlib.sha256(cls.raw).hexdigest() != EXPECTED:
            raise ValueError('requires original 9688 V2.32/JZ4730 raw C100.bin')
        out = ROOT / 'build' / 'test_framebuffer_9688'
        out.mkdir(parents=True, exist_ok=True)
        source = out / 'fixture.c'
        source.write_text('''#include "bda_graphics.h"
int fb_acquire(bda_gui_framebuffer_t *p) {
    return bda_gui_framebuffer_acquire(p);
}
int fb_present(const bda_gui_framebuffer_t *p, const u16 *s) {
    return bda_gui_framebuffer_present_rgb565(p, s);
}
''', encoding='utf-8')
        elf = out / 'fixture.elf'
        subprocess.run([
            prefix + 'gcc', '-EL', '-march=mips32', '-msoft-float',
            '-mno-abicalls', '-G0', '-fno-pic', '-O2', '-ffreestanding',
            '-fno-builtin', '-nostdlib', '-Werror', '-Wall', '-Wextra',
            '-I', str(ROOT / 'sdk' / 'include'), str(source),
            '-Wl,--build-id=none', '-Wl,-e,fb_acquire',
            '-Wl,-Ttext,0x81000000', '-o', str(elf),
        ], check=True, capture_output=True)
        image = ELFFile(io.BytesIO(elf.read_bytes()))
        cls.segments = [(s['p_vaddr'], s.data()) for s in image.iter_segments()
                        if s['p_type'] == 'PT_LOAD']
        cls.symbols = {s.name: s['st_value'] for s in image.get_section_by_name('.symtab').iter_symbols()}

    def put(self, address, value):
        self.uc.mem_write(address & 0x1fffffff, struct.pack('<I', value))

    def call(self, entry, *args, end=0x81b00000, count=40000000):
        for reg, value in zip((UC_MIPS_REG_A0, UC_MIPS_REG_A1, UC_MIPS_REG_A2, UC_MIPS_REG_A3), args):
            self.uc.reg_write(reg, value)
        self.uc.reg_write(UC_MIPS_REG_SP, 0x81bf0000)
        self.uc.reg_write(UC_MIPS_REG_RA, end)
        self.uc.emu_start(entry, end, count=count)
        self.assertEqual(self.uc.reg_read(UC_MIPS_REG_PC), end, 'instruction budget exhausted')
        return self.uc.reg_read(UC_MIPS_REG_V0)

    def setup_model(self, mirror=1):
        self.uc = Uc(UC_ARCH_MIPS, UC_MODE_MIPS32 | UC_MODE_LITTLE_ENDIAN)
        self.uc.mem_map(0, 32 * 1024 * 1024)
        self.uc.mem_map(0x1fc00000, 4096)  # JZ4730: no JZ4740 Boot ROM marker
        self.uc.mem_map(0x10010000, 4096)  # read-only GPIO input in native init
        self.uc.mem_map(0x13050000, 4096)  # modeled LCD registers
        self.uc.mem_write(0x4000, self.raw)
        # Execute real buffer setup until before panel/hardware initialization.
        self.call(0x800072ac, end=0x80007348)
        self.call(0x80007444)  # real descriptor constructor
        self.put(0xb0010090, mirror * 0x2000)
        self.call(0x801340d0)  # real getter + GPIO query + direction latch
        self.put(0xb3050030, 8)
        self.put(0xb3050040, 0x004aa820)
        # Build the original GUI backend, stubbing only physical panel init.
        self.put(0x804a9840, 0x803e2c60)
        hardware_init = struct.unpack_from('<I', self.raw, 0x8049f720-0x80004000)[0]
        from unicorn import UC_HOOK_CODE
        def stub_panel(uc, address, size, user):
            uc.reg_write(UC_MIPS_REG_V0, 0)
            uc.reg_write(UC_MIPS_REG_PC, uc.reg_read(UC_MIPS_REG_RA))
        hook = self.uc.hook_add(UC_HOOK_CODE, stub_panel, begin=hardware_init, end=hardware_init)
        self.call(0x800b3c10, 0x803e2d40)
        self.uc.hook_del(hook)
        self.put(0x80a09bd0, 0x803e2d40)
        self.put(0x81c00004, 0x8025d4a0)
        for address, data in self.segments:
            self.uc.mem_write(address & 0x1fffffff, data)
        self.descriptor = 0x81100000
        self.source = 0x81200000
        self.buffer = 0x01f82000
        self.size = 240 * 320 * 2

    def acquire(self):
        return self.call(self.symbols['fb_acquire'], self.descriptor)

    def description(self):
        return struct.unpack('<7I', self.uc.mem_read(self.descriptor & 0x1fffffff, 28))

    def test_native_mapping_and_complete_frame_match_for_both_gpio_values(self):
        points = [(0, 0), (239, 0), (0, 319), (239, 319), (119, 159)]
        points += [((i * 47) % 240, (i * 73) % 320) for i in range(1, 30)]
        for mirror in (0, 1):
            with self.subTest(mirror=mirror):
                self.setup_model(mirror)
                self.assertEqual(self.acquire(), 0)
                d = self.description()
                self.assertEqual(d, (0xa1f82000, 240, 320, 480, mirror, 1-mirror, 1))
                self.uc.mem_write(self.buffer, bytes(self.size))
                source = bytearray(self.size)
                for i, (x, y) in enumerate(points):
                    color = ((i+1) * 0x723) & 0xffff
                    struct.pack_into('<H', source, 2*(y*240+x), color)
                    self.call(0x80134150, x, y, color)  # original pixel mapper is the oracle
                expected = bytes(self.uc.mem_read(self.buffer, self.size))
                self.uc.mem_write(self.buffer-4, b'HEAD')
                self.uc.mem_write(self.buffer+self.size, b'TAIL')
                self.uc.mem_write(self.buffer, b'\xa5' * self.size)
                self.uc.mem_write(self.source & 0x1fffffff, bytes(source))
                self.assertEqual(self.call(self.symbols['fb_present'], self.descriptor, self.source), 0)
                self.assertEqual(bytes(self.uc.mem_read(self.buffer, self.size)), expected)
                self.assertEqual(bytes(self.uc.mem_read(self.buffer-4, 4)), b'HEAD')
                self.assertEqual(bytes(self.uc.mem_read(self.buffer+self.size, 4)), b'TAIL')

    def test_relocated_scan_buffer_is_accepted_without_fixed_pixel_address(self):
        self.setup_model()
        relocated = 0x01e80000
        self.put(0x8037fa08, 0xa0000000 | relocated)
        self.put(0x804d9870, 0xa0000000 | relocated)
        self.put(0x804aa824, relocated)
        self.assertEqual(self.acquire(), 0)
        self.assertEqual(self.description()[0], 0xa0000000 | relocated)

    def test_unknown_layout_and_other_chip_are_rejected(self):
        self.setup_model()
        self.uc.mem_write(0x1fc00000, 'JZ4740'.encode('utf-16-le'))
        self.assertEqual(self.acquire(), 0xffffffff)
        self.assertEqual(self.description(), (0,)*7)
        self.setup_model()
        self.put(0x800195a0, 0x24020141)  # original getter now returns unknown 0x141
        self.assertEqual(self.acquire(), 0xffffffff)

    def test_private_globals_and_unrelated_rom_changes_do_not_gate_acquire(self):
        self.setup_model()
        for address in (0x8037f9d4, 0x804d9870, 0x804d9874, 0x80134150):
            self.put(address, 0)
        relocated = 0x81800000
        self.uc.mem_write(relocated & 0x1fffffff, bytes(self.uc.mem_read(0x25d4a0, 0x754)))
        self.put(0x81c00004, relocated)
        self.assertEqual(self.acquire(), 0)
        self.assertEqual(self.description(), (0xa1f82000,240,320,480,1,0,1))

    def test_bad_runtime_layouts_and_dma_are_rejected(self):
        for address, value in (
            (0x803e2d40, 320), (0x803e2d44, 240), (0x803e2d54, 32),
            (0x8037fa08, 0xa1f82002), (0x8037fa08, 0xa1fffffc),
            (0xb3050030, 0),
            (0xb3050040, 0x004aa824), (0xb3050040, 0x01fffff0),
            (0x804aa820, 0x004aa830), (0x804aa824, 0x01f82004),
            (0x804aa82c, 0xd0009600), (0x804aa82c, 0xc0009500),
        ):
            with self.subTest(address=hex(address), value=hex(value)):
                self.setup_model()
                self.put(address, value)
                self.assertEqual(self.acquire(), 0xffffffff)

    def test_existing_c200_layouts_are_unchanged(self):
        for value in (0x130, 0x131):
            with self.subTest(value=hex(value)):
                self.setup_model()
                self.put(0x800195a0, 0x24020000 | value)
                self.assertEqual(self.acquire(), 0)
                self.assertEqual(self.description(), (0xa1f82000,240,320,480,int(value==0x130),0,2))

    def test_present_rejects_invalid_arguments_without_writing(self):
        self.setup_model()
        self.assertEqual(self.acquire(), 0)
        before = bytes(self.uc.mem_read(self.buffer, self.size))
        self.assertEqual(self.call(self.symbols['fb_acquire'], 0), 0xffffffff)
        for descriptor, source in ((0,self.source), (self.descriptor,0), (self.descriptor,self.source+2)):
            self.assertEqual(self.call(self.symbols['fb_present'], descriptor, source), 0xffffffff)
        self.put(self.descriptor+20, 1)  # incompatible simultaneous 180 + vertical flags
        self.assertEqual(self.call(self.symbols['fb_present'], self.descriptor,self.source), 0xffffffff)
        self.assertEqual(bytes(self.uc.mem_read(self.buffer,self.size)), before)

    def test_original_queries_on_other_local_firmwares(self):
        cases = [
            ('BBK9588_FIRMWARE', '02a16107b11a3281067871c6fe3d4c289c910d8dfa9924573dd87f00351d6525',
             0x80280e60, 0x803ada00, 0x80474030),
            ('BBK9588_FIRMWARE_JZ4730', 'c7a4ba34d5a4c006f88b7e9e0c0a991b2b1e7a1ec8896859f0cc3dfb18e44270',
             0x80253f90, 0x803b27d0, 0x8047900c),
            ('BBK9688_FIRMWARE_JZ4740', '7ec707b69a1f4fa7016856b2eba6900412d02d7daefc8b4d11654c63731abca0',
             0x8029c0a0, 0x803e3020, 0x804a9b64),
        ]
        ran = 0
        from unicorn import UC_HOOK_CODE
        for env, expected, gui, backend, backend_global in cases:
            if not os.environ.get(env): continue
            with self.subTest(firmware=env):
                raw = Path(os.environ[env]).read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), expected)
                def word(address): return struct.unpack_from('<I', raw, address-0x80004000)[0]
                def signed(value): return (value&65535) if value&65535 < 32768 else (value&65535)-65536
                self.setup_model()
                self.uc.mem_write(0x4000, raw)
                metric, init = word(gui+0x300), word(backend+0x128)
                device = ((word(init)&65535)<<16) + signed(word(init+4))
                hardware_init = word(device+0x10)
                context = ((word(metric+4)&65535)<<16) + signed(word(metric+8))
                def stub_panel(uc, address, size, user):
                    uc.reg_write(UC_MIPS_REG_V0, 0)
                    uc.reg_write(UC_MIPS_REG_PC, uc.reg_read(UC_MIPS_REG_RA))
                hook = self.uc.hook_add(UC_HOOK_CODE,stub_panel,begin=hardware_init,end=hardware_init)
                self.call(init, backend+0xe0)
                self.uc.hook_del(hook)
                self.put(backend_global, backend)
                self.put(context+0x10, backend+0xe0)
                self.put(0x81c00004, gui)
                # Model the runtime scan pointer only; all queried code is original.
                getter = word(gui+0x6b0)
                screen_global = ((word(getter)&65535)<<16) + signed(word(getter+8))
                self.put(screen_global, 0xa1f82000)
                self.assertEqual(self.acquire(), 0)
                self.assertEqual(self.description(), (0xa1f82000,240,320,480,1,0,2))
                ran += 1
        if not ran: self.skipTest('set optional 9588/9688 firmware environment variables')


if __name__ == '__main__':
    unittest.main()
