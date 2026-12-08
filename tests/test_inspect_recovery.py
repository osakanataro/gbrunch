import gzip, pathlib, shutil, subprocess, sys, unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'tools'))
from inspect_recovery import decompress  # noqa: E402


def cpio(*files):
    out = b''
    for ino, (name, data) in enumerate(list(files) + [('TRAILER!!!', b'')], 1):
        n = name.encode() + b'\0'
        fields = [ino if name != 'TRAILER!!!' else 0, 0o100644 if data else 0, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(n), 0]
        h = b'070701' + b''.join(b'%08x' % v for v in fields) + n
        out += h + bytes(-len(h) % 4) + data + bytes(-len(data) % 4)
    return out


class Decompress(unittest.TestCase):
    def test_plain_and_gzip(self):
        a = cpio(('init', b'x'))
        self.assertEqual(decompress(a), a)
        self.assertEqual(decompress(gzip.compress(a)), a)

    def test_padding_kept(self):
        a, b = cpio(('a', b'1')), cpio(('b', b'22'))
        self.assertEqual(decompress(a + bytes(12) + b), a + bytes(12) + b)

    def test_microcode_then_compressed(self):
        # Ruby 17068098 vendor_boot: plain early-microcode cpio, then a compressed cpio
        ucode, main = cpio(('kernel/x86/microcode/GenuineIntel.bin', b'u' * 9)), cpio(('init', b'main'))
        self.assertEqual(decompress(ucode + gzip.compress(main)), ucode + main)

    @unittest.skipUnless(shutil.which('lz4'), 'lz4 not installed')
    def test_microcode_then_lz4_legacy(self):
        ucode, main = cpio(('kernel/x86/microcode/GenuineIntel.bin', b'u' * 9)), cpio(('init', b'main'))
        lz = subprocess.check_output(['lz4', '-l', '-c'], input=main)
        out = decompress(ucode + lz)
        self.assertTrue(out.startswith(ucode) and b'main' in out and b'\x02\x21\x4c\x18' not in out)

    def test_unknown_data_rejected(self):
        with self.assertRaises(ValueError):
            decompress(cpio(('a', b'1')) + b'garbage!')


if __name__ == '__main__':
    unittest.main()
