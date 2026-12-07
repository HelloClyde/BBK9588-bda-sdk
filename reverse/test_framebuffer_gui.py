"""Compiled SDK against relocatable modeled GUI APIs; no factory ROM needed."""
from pathlib import Path
import io
import os
import struct
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bda_compile_c import bundled_prefix, find_tool
import test_framebuffer_9688 as native
from test_framebuffer_9688 import HAVE_MODEL, ROOT
if HAVE_MODEL:
    from elftools.elf.elffile import ELFFile
    from unicorn import Uc, UC_ARCH_MIPS, UC_MODE_MIPS32, UC_MODE_LITTLE_ENDIAN, UC_HOOK_MEM_READ

HARNESS = r'''
#include "bda_graphics.h"
u32 metrics[7]={65536,240,320,239,319,16,2};
u32 colors[5]={0,0xf800,0x07e0,0x001f,0xffff};
u32 screen=0xa1f82000,orientation=0x140,mirror=1,unstable,calls[3];
u32 gui[0x754/4];
u32 metric(u32 c,u32 i) { return c || i>=7 ? ~0u : metrics[i]; }
u32 rgb(u32 c,u32 r,u32 g,u32 b) {
    return c ? ~0u : colors[r&&g&&b ? 4 : r ? 1 : g ? 2 : b ? 3 : 0];
}
u32 buffer(void) { return screen+((unstable&1)&&calls[0]++ ? 4 : 0); }
u32 query(void) { return orientation+((unstable&2)&&calls[1]++ ? 1 : 0); }
u32 mirror_query(void) { return mirror^((unstable&4)&&calls[2]++ ? 1 : 0); }
u32 init_gui(void) {
    gui[0x300/4]=(u32)metric; gui[0x378/4]=(u32)rgb;
    gui[0x6b0/4]=(u32)buffer; gui[0x738/4]=(u32)query;
    gui[0x74c/4]=(u32)mirror_query; return (u32)gui;
}
int fb_acquire(bda_gui_framebuffer_t *p) { return bda_gui_framebuffer_acquire(p); }
int fb_present(const bda_gui_framebuffer_t *p,const u16 *s) {
    return bda_gui_framebuffer_present_rgb565(p,s);
}
'''


@unittest.skipUnless(HAVE_MODEL,'requires unicorn and pyelftools')
class FramebufferGuiTest(unittest.TestCase):
    # Share execution helpers, without inheriting ROM-dependent test cases.
    put=native.Framebuffer9688Test.put
    acquire=native.Framebuffer9688Test.acquire
    description=native.Framebuffer9688Test.description

    def call(self, entry, *args, **kwargs):
        kwargs.setdefault('count',100_000_000)
        return native.Framebuffer9688Test.call(self,entry,*args,**kwargs)

    @classmethod
    def setUpClass(cls):
        prefix=os.environ.get('BDA_TOOLCHAIN_PREFIX') or bundled_prefix() or 'mipsel-none-elf-'
        try: gcc=find_tool(prefix,'gcc')
        except SystemExit as exc: raise unittest.SkipTest(str(exc))
        folder=ROOT/'build/test_framebuffer_gui'
        folder.mkdir(parents=True,exist_ok=True)
        source,elf=folder/'fixture.c',folder/'fixture.elf'
        source.write_text(HARNESS,encoding='ascii')
        subprocess.run([gcc,'-EL','-march=mips32','-msoft-float','-mno-abicalls',
                        '-G0','-fno-pic','-O2','-ffreestanding','-fno-builtin',
                        '-nostdlib','-Werror','-Wall','-Wextra','-I',str(ROOT/'sdk/include'),
                        str(source),'-Wl,--build-id=none','-Wl,-e,fb_acquire',
                        '-Wl,-Ttext,0x81000000','-o',str(elf)],check=True,capture_output=True)
        image=ELFFile(io.BytesIO(elf.read_bytes()))
        cls.segments=[(s['p_vaddr'],s.data()) for s in image.iter_segments() if s['p_type']=='PT_LOAD']
        cls.symbols={s.name:s['st_value'] for s in image.get_section_by_name('.symtab').iter_symbols()}

    def setup_model(self):
        self.uc=Uc(UC_ARCH_MIPS,UC_MODE_MIPS32|UC_MODE_LITTLE_ENDIAN)
        self.uc.mem_map(0,32*1024*1024)
        self.uc.mem_map(0x1fc00000,4096)
        self.uc.mem_map(0x13050000,4096)
        for address,data in self.segments: self.uc.mem_write(address&0x1fffffff,data)
        self.descriptor,self.source,self.buffer,self.size=0x81100000,0x81200000,0x1f82000,153600
        self.uc.mem_write(0x4100,b'9688 OS')
        self.gui=self.call(self.symbols['init_gui'])
        self.put(0x81c00004,self.gui)
        self.put(0xb3050030,8); self.put(0xb3050040,0x600000)
        for index,value in enumerate((0x600000,self.buffer,0,0xc0009600)):
            self.put(0x80600000+index*4,value)

    def rejected(self):
        before=bytes(self.uc.mem_read(self.buffer,self.size))
        self.assertEqual(self.acquire(),0xffffffff)
        self.assertEqual(self.description(),(0,)*7)
        self.assertEqual(bytes(self.uc.mem_read(self.buffer,self.size)),before)

    def test_relocated_gui_and_function_entries_have_no_rom_binding(self):
        self.setup_model(); relocated=0x81700000
        self.uc.mem_write(relocated&0x1fffffff,bytes(self.uc.mem_read(self.gui&0x1fffffff,0x754)))
        for index,slot in enumerate((0x300,0x378,0x6b0,0x738,0x74c)):
            target=struct.unpack('<I',self.uc.mem_read((self.gui+slot)&0x1fffffff,4))[0]
            trampoline=0x81800000+index*16
            self.uc.mem_write(trampoline&0x1fffffff,struct.pack('<4I',
                0x3c190000|(target>>16),0x37390000|(target&65535),0x03200008,0))
            self.put(relocated+slot,trampoline)
        self.put(0x81c00004,relocated)
        self.assertEqual(self.acquire(),0)
        self.assertEqual(self.description(),(0xa1f82000,240,320,480,1,0,1))

    def test_metrics_and_rgb565_are_required(self):
        cases=[('metrics',1,320),('metrics',2,240),('metrics',5,15),('metrics',6,4),
               ('metrics',1,0xffffffff),('colors',0,1),('colors',1,0x7c00),
               ('colors',2,0x3e0),('colors',3,0xf800),('colors',4,0x7fff)]
        for symbol,index,value in cases:
            with self.subTest(symbol=symbol,index=index,value=value):
                self.setup_model(); self.put(self.symbols[symbol]+index*4,value); self.rejected()

    def test_missing_entries_and_unknown_direction_fail_closed(self):
        for slot in (0x300,0x378,0x6b0,0x738,0x74c):
            for pointer in (0,0xffffffff):
                self.setup_model(); self.put(self.gui+slot,pointer); self.rejected()
        for value in (0,0x132,0x141,0xffffffff):
            self.setup_model(); self.put(self.symbols['orientation'],value); self.rejected()
        self.setup_model(); self.put(self.symbols['mirror'],2); self.rejected()

    def test_queries_must_be_stable(self):
        for flag in (1,2,4):
            self.setup_model(); self.put(self.symbols['unstable'],flag); self.rejected()

    def test_dma_and_ram_bounds(self):
        for address,value in [(0xb3050030,0),(0xb3050040,0x600004),(0xb3050040,0x1fffff0),
                              (0x80600000,0x600010),(0x80600004,0x1f82004),
                              (0x8060000c,0xd0009600),(0x8060000c,0xc0009500)]:
            self.setup_model(); self.put(address,value); self.rejected()
        for address in (0,0xa1f82002,0xa1fffffc,0xa0002000,0x001f8200):
            self.setup_model(); self.put(self.symbols['screen'],address); self.rejected()
        for physical in (0x01e80000,0x02000000-153600):
            self.setup_model(); self.put(self.symbols['screen'],0xa0000000|physical)
            self.put(0x80600004,physical); self.assertEqual(self.acquire(),0)

    def test_changing_dma_is_rejected(self):
        self.setup_model(); reads=[]
        def change_source(uc,access,address,size,value,user):
            reads.append(address)
            if len(reads)==2: self.put(0x80600004,self.buffer+4)
        self.uc.hook_add(UC_HOOK_MEM_READ,change_source,begin=0x600004,end=0x600004)
        self.rejected(); self.assertEqual(len(reads),2)

    def test_wrong_hardware_rejected_before_controller_access(self):
        for marker in (b'9588 OS',b'unknown'):
            self.setup_model(); self.uc.mem_write(0x4100,marker)
            self.uc.mem_unmap(0x13050000,4096); self.rejected()
        self.setup_model(); self.uc.mem_write(0x1fc00000,'JZ4740'.encode('utf-16-le'))
        self.uc.mem_unmap(0x13050000,4096); self.rejected()

    def test_legacy_directions_do_not_require_mirror_query(self):
        for value in (0x130,0x131):
            self.setup_model(); self.put(self.symbols['orientation'],value); self.put(self.gui+0x74c,0)
            self.assertEqual(self.acquire(),0)
            self.assertEqual(self.description(),(0xa1f82000,240,320,480,int(value==0x130),0,2))

    def test_all_copy_directions_and_sentinels(self):
        source=b''.join(struct.pack('<H',(i*73+i//240)&65535) for i in range(76800))
        for orientation,mirror in ((0x130,1),(0x131,1),(0x140,0),(0x140,1)):
            self.setup_model(); self.put(self.symbols['orientation'],orientation)
            self.put(self.symbols['mirror'],mirror); self.assertEqual(self.acquire(),0)
            self.uc.mem_write(self.source&0x1fffffff,source)
            self.uc.mem_write(self.buffer-4,b'HEAD'); self.uc.mem_write(self.buffer+self.size,b'TAIL')
            self.assertEqual(self.call(self.symbols['fb_present'],self.descriptor,self.source),0)
            if orientation==0x131: expected=source
            elif orientation==0x140 and not mirror:
                expected=b''.join(source[i*480:(i+1)*480] for i in range(319,-1,-1))
            else: expected=b''.join(source[i:i+2] for i in range(len(source)-2,-1,-2))
            self.assertEqual(bytes(self.uc.mem_read(self.buffer,self.size)),expected)
            self.assertEqual(bytes(self.uc.mem_read(self.buffer-4,4)),b'HEAD')
            self.assertEqual(bytes(self.uc.mem_read(self.buffer+self.size,4)),b'TAIL')
