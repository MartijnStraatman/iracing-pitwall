"""Writes an .olap/.blap as iRacing does (olap.py has the layout), from a lap on the hub's grid. Five sectors
unless told otherwise: with three, a reader that takes the wrong 3 for their number would pass too."""
import struct


def lap_file(lap, kind=b"OLAP", driver="Jim", car="ferrari296gt3", track="misano\\gp", sectors=5, version=3, names="utf-8"):
    ch, L = lap["ch"], lap["track_len_m"]
    n, T = len(ch["t"]), lap["lap_time"]

    def at(k, x):
        i = min(x / 2.0, n - 1.0)
        j = min(int(i), n - 2)
        return ch[k][j] + (ch[k][j + 1] - ch[k][j]) * (i - j)
    tt = lambda x: 0.0 if x <= 0 else T if x >= L else at("t", x)
    head = bytearray(0x5B0)
    head[:4] = kind
    struct.pack_into("<I", head, 4, version)
    for off, s in ((0x10, driver), (0x90, car), (0x4FE, car), (0x53E, track)):
        s = s.encode(names)
        head[off:off + len(s)] = s
    table, body = struct.pack("<IfII", 0, T, 3, sectors), b""
    for s in range(sectors):
        a, b = L * s / sectors, L * (s + 1) / sectors
        m = int((b - a) / 2) + 1
        table += struct.pack("<ffIffffI", a, b, m, (b - a) / (m - 1), 0, 0, tt(b) - tt(a), 3)
        for k in range(m):
            x = a + (b - a) * k / (m - 1)
            body += struct.pack("<6f4B", tt(x) - tt(a), 0, 0, 0, 0, 0, round(at("thr", x) * 2.55), round(at("brk", x) * 2.55), 255, 4)
    return bytes(head) + table + body
