"""Writes an .olap/.blap as iRacing does (as far as olap.py knows the layout), from a lap on the hub's grid."""
import struct


def lap_file(lap, kind=b"OLAP", driver="Jim", car="ferrari296gt3", track="misano\\gp", sectors=3):
    ch, L = lap["ch"], lap["track_len_m"]
    n, T = len(ch["t"]), lap["lap_time"]

    def at(k, x):
        i = min(x / 2.0, n - 1.0)
        j = min(int(i), n - 2)
        return ch[k][j] + (ch[k][j + 1] - ch[k][j]) * (i - j)
    tt = lambda x: 0.0 if x <= 0 else T if x >= L else at("t", x)
    head = bytearray(0x5BC)
    head[:4] = kind
    struct.pack_into("<I", head, 4, 3)
    for off, s in ((0x10, driver), (0x90, car), (0x53E, track)):
        head[off:off + len(s)] = s.encode("latin-1")
    struct.pack_into("<fI", head, 0x5B4, T, sectors)
    table, body = b"", b""
    for s in range(sectors):
        a, b = L * s / sectors, L * (s + 1) / sectors
        m = int((b - a) / 2) + 1
        table += struct.pack("<IffIffff", 3, a, b, m, (b - a) / (m - 1), 0, 0, tt(b) - tt(a))
        for k in range(m):
            x = a + (b - a) * k / (m - 1)
            body += struct.pack("<6f4B", tt(x) - tt(a), 0, 0, 0, 0, 0, round(at("thr", x) * 2.55), round(at("brk", x) * 2.55), 255, 4)
    return bytes(head) + table + struct.pack("<I", 0) + body
