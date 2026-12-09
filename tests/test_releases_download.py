"""Release files come from GitHub for every update, checked; the cache of companion 1.3.8 and older is removed, and only
its known files (critique C1, owner 2026-12-08: "1").  The network is stubbed: releases._get serves a built zip."""
import hashlib
import io
import os
import shutil
import struct
import tempfile
import unittest
import zipfile

from meter121 import paths, releases


def bootloader_image():
    """A blimage.bin that passes check_bootloader_image: SP 0x2000C000, every vector a Thumb address inside it."""
    n = releases.BL_VECTORS * 4 + 64
    words = [releases.BL_STACK_TOP] + [releases.BL_BASE + releases.BL_VECTORS * 4 + 1] * (releases.BL_VECTORS - 1)
    img = bytearray(struct.pack('<%dI' % len(words), *words)) + bytes(n - len(words) * 4)
    return bytes(img)


def install_file(boot):
    """install.bin: starter (SP, reset vector inside it), header 'BLH2' at 0x400, the image at 0x500, half-page size."""
    data = bytearray(0x500 + len(boot))
    struct.pack_into('<II', data, 0, 0x20002000, 0x08000013)
    struct.pack_into('<I', data, 0x400, 0x32484C42)
    data[0x500:] = boot
    data += bytes(-len(data) % 128)
    return bytes(data)


def zip_of(files):
    b = io.BytesIO()
    with zipfile.ZipFile(b, 'w') as z:
        for name, data in files.items():
            z.writestr(name, data)
    return b.getvalue()


class Download(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.old = os.path.join(self.tmp, 'cache', '121GW-Companion')
        self.cfg = os.path.join(self.tmp, 'cfg', '121GW-Companion')
        saved = paths.old_cache_dir, paths.config_dir, releases._get
        paths.old_cache_dir = lambda: self.old
        paths.config_dir = lambda: self.cfg
        self.addCleanup(lambda: (setattr(paths, 'old_cache_dir', saved[0]), setattr(paths, 'config_dir', saved[1]),
                                 setattr(releases, '_get', saved[2])))
        self.boot = bootloader_image()
        self.assertIsNone(releases.check_bootloader_image(self.boot))
        self.inst = install_file(self.boot)
        self.assertIsNone(releases.check_install(self.inst))
        self.serve({})
        self.got = []

    def serve(self, assets, bad_sum=False):
        """assets: zip name -> bytes; the .sha256 files are made from them (wrong when bad_sum)."""
        def get(url):
            self.got.append(url)
            name = url.rsplit('/', 1)[1]
            if name.endswith('.sha256'):
                blob = assets[name[:-7]]
                return (('0' * 64) if bad_sum else hashlib.sha256(blob).hexdigest()).encode() + b'  ' + name[:-7].encode()
            return assets[name]
        releases._get = get

    def plant(self, tag, files):
        os.makedirs(os.path.join(self.old, tag), exist_ok=True)
        for name, data in files.items():
            with open(os.path.join(self.old, tag, name), 'wb') as f:
                f.write(data)

    def test_cached_files_are_not_used_and_removed(self):
        self.serve({'bootloader-bl-v1.1.7.zip': zip_of({'install.bin': self.inst, 'blimage.bin': self.boot})})
        self.plant('bl-v1.1.7', {'install.bin': self.inst, 'blimage.bin': b'\x00' * 16})     # damaged cache
        inst, boot = releases.bootloader_files('bl-v1.1.7')
        self.assertEqual((inst, boot), (self.inst, self.boot))
        self.assertEqual(len(self.got), 2)                     # the zip and its .sha256 were downloaded
        self.assertFalse(os.path.exists(self.old))             # emptied, so removed
        releases.bootloader_files('bl-v1.1.7')                 # a second update downloads again
        self.assertEqual(len(self.got), 4)
        self.assertFalse(os.path.exists(self.old))             # and writes nothing

    def test_only_known_files_are_deleted(self):
        self.serve({'bootloader-bl-v1.1.7.zip': zip_of({'install.bin': self.inst, 'blimage.bin': self.boot})})
        self.plant('v1.3.7', {'EEVBlog.bin': b'x', 'EEVBlog.bin.part': b'x', 'notes.txt': b'keep'})
        self.plant('bl-v1.1.5', {'install.bin': b'x', 'blimage.bin': b'x'})
        self.plant('photos', {'EEVBlog.bin': b'not ours'})     # not a release tag folder
        releases.bootloader_files('bl-v1.1.7')
        self.assertEqual(sorted(os.listdir(self.old)), ['photos', 'v1.3.7'])
        self.assertEqual(os.listdir(os.path.join(self.old, 'v1.3.7')), ['notes.txt'])
        self.assertEqual(os.listdir(os.path.join(self.old, 'photos')), ['EEVBlog.bin'])

    def test_settings_folder_is_left_alone(self):
        """XDG_CACHE_HOME and XDG_CONFIG_HOME set to one folder: the old cache folder is the settings folder."""
        self.cfg = self.old
        self.serve({'bootloader-bl-v1.1.7.zip': zip_of({'install.bin': self.inst, 'blimage.bin': self.boot})})
        self.plant('v1.3.7', {'EEVBlog.bin': b'x'})
        releases.bootloader_files('bl-v1.1.7')
        self.assertTrue(os.path.isfile(os.path.join(self.old, 'v1.3.7', 'EEVBlog.bin')))

    def test_linked_folder_is_left_alone(self):
        real = os.path.join(self.tmp, 'elsewhere')
        os.makedirs(os.path.join(real, 'v1.3.7'))
        with open(os.path.join(real, 'v1.3.7', 'EEVBlog.bin'), 'wb') as f:
            f.write(b'x')
        os.makedirs(os.path.dirname(self.old))
        os.symlink(real, self.old)
        self.serve({'bootloader-bl-v1.1.7.zip': zip_of({'install.bin': self.inst, 'blimage.bin': self.boot})})
        releases.bootloader_files('bl-v1.1.7')
        self.assertTrue(os.path.isfile(os.path.join(real, 'v1.3.7', 'EEVBlog.bin')))

    def test_sha256_mismatch_is_refused(self):
        self.serve({'bootloader-bl-v1.1.7.zip': zip_of({'install.bin': self.inst, 'blimage.bin': self.boot})},
                   bad_sum=True)
        with self.assertRaises(releases.ReleaseError):
            releases.bootloader_files('bl-v1.1.7')

    def test_damaged_blimage_in_the_zip_is_refused(self):
        bad = bytearray(self.boot)
        struct.pack_into('<I', bad, 16 * 4, 0x08001352)        # vector 16 even and outside: not a Thumb address inside
        inst = install_file(bytes(bad))
        self.serve({'bootloader-bl-v1.1.7.zip': zip_of({'install.bin': inst, 'blimage.bin': bytes(bad)})})
        with self.assertRaises(releases.ReleaseError) as cm:
            releases.bootloader_files('bl-v1.1.7')
        self.assertIn('blimage.bin', str(cm.exception))

    def test_empty_blimage_in_the_zip_is_refused(self):
        self.serve({'bootloader-bl-v1.1.7.zip': zip_of({'install.bin': self.inst, 'blimage.bin': b''})})
        with self.assertRaises(releases.ReleaseError):
            releases.bootloader_files('bl-v1.1.7')

    def test_firmware_image_is_downloaded_every_time(self):
        self.plant('v1.3.7', {'EEVBlog.bin': b'stale'})
        fw = bytearray(4096)
        struct.pack_into('<II', fw, 0, 0x20014000, 0x08006101)
        self.serve({'firmware-v1.3.7.zip': zip_of({'2_fast/EEVBlog.bin': bytes(fw)})})
        self.assertIsNone(releases.check_image(bytes(fw)))
        self.assertEqual(releases.image('v1.3.7'), bytes(fw))
        self.assertEqual(len(self.got), 2)
        self.assertFalse(os.path.exists(self.old))


if __name__ == '__main__':
    unittest.main()
