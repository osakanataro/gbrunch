#!/usr/bin/env python3
"""Make a recovery-style raw disk of a newer build from an older official recovery and the partitions of an OTA.

    ota_to_raw.py --base OLD.raw --images DIR --output NEW.raw

DIR holds NAME.img for the partitions of the OTA's target build, already checked against the payload manifest
(tools/ota_payload.py extract for a full OTA; AOSP ota_extractor for a delta). The output is OLD.raw with:
  * boot, init_boot, vendor_boot, vbmeta, pvmfw (when given) written to NAME_a, the rest of the partition zeroed;
  * super rebuilt: every logical partition keeps its place in the order of the old layout and is packed again at
    the super block device's alignment (1 MiB), as Google's own images are. Given partitions (NAME_a from NAME.img)
    take their new size; the others (system_b) keep their bytes. The LP metadata extents and checksums are
    rewritten in every slot; the gaps between partitions are zero.
Everything else (GPT, recovery_a, ota_recovery_a, KERN/ROOT, EFI) is OLD.raw's. Compare the result with the
official recovery of the target build, where there is one, to see what an OTA alone does not carry.
The output stays local, like any recovery image.
"""
import argparse, hashlib, os, pathlib, struct, sys

SECTOR = 512
BOOT_PARTS = ['boot', 'init_boot', 'vendor_boot', 'vbmeta', 'pvmfw']


def gpt(f):
    f.seek(512)
    h = f.read(92)
    if h[:8] != b'EFI PART':
        raise SystemExit('no GPT')
    lba, count, esz = struct.unpack_from('<QII', h, 72)
    f.seek(lba * 512)
    t = f.read(count * esz)
    out = {}
    for i in range(count):
        e = t[i * esz:(i + 1) * esz]
        n = e[56:128].decode('utf-16-le').rstrip('\0')
        if n:
            a, b = struct.unpack_from('<QQ', e, 32)
            out[n] = (a * 512, (b - a + 1) * 512)
    return out


def read_lp(f, base):
    f.seek(base + 4096)
    g = f.read(4096)
    if struct.unpack_from('<I', g)[0] != 0x616c4467:
        raise SystemExit('no LP geometry')
    mms, slots, _ = struct.unpack_from('<III', g, 40)
    meta = base + 3 * 4096
    blobs = []
    for i in range(slots * 2):
        f.seek(meta + i * mms)
        hdr = f.read(256)
        hsize, tsize = struct.unpack_from('<I', hdr, 8)[0], struct.unpack_from('<I', hdr, 44)[0]
        f.seek(meta + i * mms)
        blobs.append(f.read(hsize + tsize))
    if any(b != blobs[0] for b in blobs):
        raise SystemExit('LP metadata slots differ; refusing to rewrite them')
    return meta, mms, slots, bytearray(blobs[0])


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--base', required=True, type=pathlib.Path)
    ap.add_argument('--images', required=True, type=pathlib.Path)
    ap.add_argument('--output', required=True, type=pathlib.Path)
    a = ap.parse_args()
    if a.output.exists():
        ap.error('output exists')
    imgs = {p.stem: p for p in a.images.glob('*.img')}
    with open(a.base, 'rb') as f:
        parts = gpt(f)
        sbase, ssize = parts['super']
        meta, mms, slots, md = read_lp(f, sbase)
    hsize = struct.unpack_from('<I', md, 8)[0]
    t = md[hsize:]
    descs = [struct.unpack_from('<III', md, 80 + 12 * i) for i in range(4)]
    (po, pn, ps), (eo, en, es), _, (bo, bn, bs) = descs
    first_sector, alignment = struct.unpack_from('<QI', t, bo)[0], struct.unpack_from('<I', t, bo + 8)[0]
    dev_size = struct.unpack_from('<Q', t, bo + 16)[0]
    # (name, extent index, old start sector, old sectors)
    rows = []
    for i in range(pn):
        e = t[po + i * ps:po + (i + 1) * ps]
        name = e[:36].rstrip(b'\0').decode()
        first, num = struct.unpack_from('<II', e, 40)
        if num == 0:
            continue
        if num != 1:
            raise SystemExit('%s has %d extents; only single-extent layouts are handled' % (name, num))
        sectors, ttype, tdata, _ = struct.unpack_from('<QIQI', t, eo + first * es)
        if ttype != 0:
            raise SystemExit('%s is not a linear extent' % name)
        rows.append((name, first, tdata, sectors))
    rows.sort(key=lambda r: r[2])
    plan, cursor = [], first_sector * SECTOR
    for name, ext, old_start, old_sectors in rows:
        src = imgs.get(name[:-2]) if name.endswith('_a') else None
        size = src.stat().st_size if src else old_sectors * SECTOR
        if size % SECTOR:
            raise SystemExit('%s: %d bytes is not a whole number of sectors' % (src, size))
        cursor = (cursor + alignment - 1) // alignment * alignment
        plan.append((name, ext, cursor, size, src, old_start * SECTOR))
        struct.pack_into('<QQ', t, eo + ext * es, size // SECTOR, 0)
        struct.pack_into('<Q', t, eo + ext * es + 12, cursor // SECTOR)
        cursor += size
    if cursor > dev_size:
        raise SystemExit('new layout needs %d bytes, super has %d' % (cursor, dev_size))
    md[hsize:] = t
    struct.pack_into('32s', md, 48, hashlib.sha256(bytes(t)).digest())   # tables_checksum
    md[12:44] = bytes(32)
    md[12:44] = hashlib.sha256(bytes(md[:hsize])).digest()                # header_checksum
    for name, ext, start, size, src, old in plan:
        print('%-14s %12d bytes at super+%-11d %s' % (name, size, start, 'from ' + src.name if src else 'kept'))

    # Write: OLD.raw sparsely, except super (rebuilt) and the boot partitions (replaced).
    replaced = {}
    for n in BOOT_PARTS:
        if n in imgs:
            off, psize = parts[n + '_a']
            if imgs[n].stat().st_size > psize:
                raise SystemExit('%s does not fit %s_a' % (imgs[n], n))
            replaced[off] = (psize, imgs[n])
    holes = sorted([(sbase, ssize)] + [(o, s) for o, (s, _) in replaced.items()])
    tmp = a.output.with_name(a.output.name + '.part')
    total = a.base.stat().st_size
    chunk = 1 << 20
    with open(a.base, 'rb') as f, open(tmp, 'xb') as o:
        o.truncate(total)
        pos = 0
        for hs, hl in holes + [(total, 0)]:
            f.seek(pos)
            while pos < hs:
                b = f.read(min(chunk, hs - pos))
                if b.strip(b'\0'):
                    o.seek(pos)
                    o.write(b)
                pos += len(b)
            pos = hs + hl
        for off, (psize, img) in replaced.items():
            o.seek(off)
            o.write(img.read_bytes())
        # super: geometry and metadata from OLD (geometry unchanged), new metadata in every slot
        f.seek(sbase)
        o.seek(sbase)
        o.write(f.read(3 * 4096))
        for i in range(slots * 2):
            o.seek(meta + i * mms)
            o.write(md)
        for name, ext, start, size, src, old in plan:
            o.seek(sbase + start)
            s = open(src, 'rb') if src else f
            if not src:
                f.seek(sbase + old)
            left = size
            while left:
                b = s.read(min(chunk, left))
                if not b:
                    raise SystemExit('short read in ' + name)
                if b.strip(b'\0'):
                    o.write(b)
                else:
                    o.seek(len(b), 1)
                left -= len(b)
            if src:
                s.close()
    tmp.rename(a.output)
    print('wrote', a.output)
    return 0


if __name__ == '__main__':
    sys.exit(main())
