"""Writes a season schedule PDF laid out as iRacing's (iText: a table of contents, then a heading and a table
per series), with made-up series, for season.py."""
import datetime as dt
import textwrap
import zlib

WHEN = "Races Saturdays 9 and 19 GMT and Sundays 17 GMT"
TRACKS = ["Autodromo Nazionale Monza - Grand Prix", "Road America - Full Course", "Circuit Paul Ricard - Grand Prix",
          "Circuit des 24 Heures du Mans - 24 Heures du Mans", "Nürburgring Grand-Prix-Strecke - Grand Prix", "Mount Panorama Circuit"]


def esc(s):
    return s.encode("cp1252").replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def text(x, y, font, size, s):
    return b"BT\n1 0 0 1 %d %d Tm\n/%s %d Tf\n0 0 0 rg\n(%s)Tj\n0 g\nET\n" % (x, y, font, size, esc(s))


def schedule_pdf(first, tracks=TRACKS, when=WHEN, name="GT Endurance Series by Somebody", minutes=180, per_page=4):
    """The season's PDF: `name`'s weeks from `first` (a date) on, between two other series. per_page: its table
    goes on to the next page after so many weeks."""
    pages, toc = [], b"BT\n36 756 Td\n"
    for s in ("SPORTS CAR", name + " - 2027 Season 1", "Another Series - 2027 Season 1"):
        toc += b"60 -18 Td\n/F2 12 Tf\n(%s)Tj\n( . . . . . . . . .)Tj\n" % esc(s)
    pages.append(toc + b"ET\n")

    def series(title, when, rows, length):
        page = text(58, 740, b"F2", 14, title + " - 2027 Season 1") + text(58, 726, b"F2", 14, "Ferrari 296 GT3, Porsche 911 GT3 R (992)")
        page += text(58, 712, b"F2", 14, "Class D 4.0 --> Pro/WC 4.0, Team racing")
        lines = textwrap.wrap(when, 48)
        for i, s in enumerate(lines):
            page += text(58, 698 - 14 * i, b"F2", 14, s)
        page += text(58, 640, b"F2", 12, "Min entries for official: 6 | Split at: 60 | Drops: 4")
        for i, track in enumerate(rows):
            if i and i % per_page == 0:
                pages.append(page + text(299, 18, b"F1", 12, str(len(pages) + 1)))
                page = b""
            y, day = 600 - 40 * (i % per_page), first + dt.timedelta(weeks=i)
            page += text(58, y, b"F1", 9, f"Week {i + 1} ({day.isoformat()})")
            for k, s in enumerate(textwrap.wrap(track, 44) + [f"({day.isoformat()} 13:10 1x)"]):
                page += text(158, y - 9 * k, b"F1", 9, s)
            page += text(358, y, b"F1", 9, "Rain possible, Rolling start, Local") + text(358, y - 9, b"F1", 9, "enforced cautions, Max 16 drivers")
            for k, s in enumerate(length.split("|")):
                page += text(518, y - 9 * k, b"F1", 9, s)
        pages.append(page + text(299, 18, b"F1", 12, str(len(pages) + 1)))
    series("A Sprint Series", "Races every 2 hours on the hour", ["Okayama International Circuit - Full Course"], "20 laps")
    series(name, when, tracks, f"{minutes}|mins")
    series("Another Series", "Races Friday at 19 GMT", ["Tsukuba Circuit - 2000 Full"], "90|mins")

    out, n = b"%PDF-1.4\n", 3
    for p in pages:
        z = zlib.compress(p)
        out += b"%d 0 obj\n<</Length %d/Filter/FlateDecode>>stream\n%s\nendstream\nendobj\n" % (n, len(z), z)
        out += b"%d 0 obj\n<</Type/Page/MediaBox[0 0 612 792]/Resources<</Font<</F1 1 0 R/F2 2 0 R>>>>/Contents %d 0 R/Parent 99 0 R>>\nendobj\n" % (n + 1, n)
        n += 2
    return out + b"%%EOF\n"
