#!/usr/bin/env python3
"""Print the logical partitions of an Android super partition (LP metadata, liblp format v10).

    lp_extents.py IMAGE [--super-offset BYTES] [--json]

IMAGE is a whole disk image (the super partition is found in its GPT) or a bare super image (offset 0).
Each partition is listed with its absolute byte offset in IMAGE and its size, when it is one linear extent.
Used to pin a recovery build's vendor_a offset (assemble_external_lab.RECOVERIES 'vendor_offset').
"""
import argparse, json, struct, sys

LP_GEOMETRY_MAGIC = 0x616c4467
LP_HEADER_MAGIC = 0x414c5030
SECTOR = 512


def gpt_super(f):
    f.seek(512)
    h = f.read(92)
    if h[:8] != b'EFI PART':
        return None
    lba, count, esz = struct.unpack_from('<QII', h, 72)
    f.seek(lba * 512)
    table = f.read(count * esz)
    for i in range(count):
        e = table[i * esz:(i + 1) * esz]
        name = e[56:128].decode('utf-16-le').rstrip('\0')
        if name == 'super':
            first, = struct.unpack_from('<Q', e, 32)
            return first * 512
    return None


def partitions(f, base):
    # Primary geometry at base+4096; metadata slot 0 after the two geometry copies (base+4096+2*4096).
    f.seek(base + 4096)
    g = f.read(52)
    magic, struct_size = struct.unpack_from('<II', g, 0)
    if magic != LP_GEOMETRY_MAGIC:
        raise ValueError('no LP geometry at %d' % (base + 4096))
    metadata_max_size, slot_count = struct.unpack_from('<II', g, 40)
    meta = base + 4096 + 2 * 4096
    f.seek(meta)
    hdr = f.read(256)
    magic, major, minor, hsize = struct.unpack_from('<IHHI', hdr, 0)
    if magic != LP_HEADER_MAGIC:
        raise ValueError('no LP metadata header at %d' % meta)
    # header: magic, major, minor, header_size, header_checksum[32], tables_size, tables_checksum[32],
    # then four table descriptors (offset, num_entries, entry_size): partitions, extents, groups, block_devices.
    off = 4 + 2 + 2 + 4 + 32 + 4 + 32
    descs = [struct.unpack_from('<III', hdr, off + 12 * i) for i in range(4)]
    f.seek(meta + hsize)
    tables = f.read(struct.unpack_from('<I', hdr, 44)[0])
    po, pn, ps = descs[0]
    eo, en, es = descs[1]
    exts = []
    for i in range(en):
        num_sectors, target_type, target_data, target_source = struct.unpack_from('<QIQI', tables, eo + i * es)
        exts.append((num_sectors, target_type, target_data, target_source))
    out = []
    for i in range(pn):
        e = tables[po + i * ps:po + (i + 1) * ps]
        name = e[:36].rstrip(b'\0').decode()
        attrs, first, num, group = struct.unpack_from('<IIII', e, 36)
        mine = exts[first:first + num]
        size = sum(x[0] for x in mine) * SECTOR
        linear = [x for x in mine if x[1] == 0]
        offset = base + linear[0][2] * SECTOR if len(mine) == 1 and linear else None
        out.append({'name': name, 'size': size, 'offset': offset, 'extents': len(mine)})
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('image')
    ap.add_argument('--super-offset', type=int)
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args()
    with open(a.image, 'rb') as f:
        base = a.super_offset if a.super_offset is not None else gpt_super(f)
        if base is None:
            base = 0
        parts = partitions(f, base)
    if a.json:
        print(json.dumps({'super_offset': base, 'partitions': parts}, indent=1))
    else:
        print('super at %d' % base)
        for p in parts:
            print('%-16s %12d bytes  offset %s  (%d extent%s)' % (p['name'], p['size'], p['offset'], p['extents'], '' if p['extents'] == 1 else 's'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
