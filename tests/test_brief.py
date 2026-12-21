"""Regressietest voor kies_brief (het Vandaag-blok).
    python3 tests/test_brief.py"""
import sys, os
from datetime import datetime, timezone, timedelta
HIER = os.path.dirname(os.path.abspath(__file__))
os.chdir(os.path.dirname(HIER)); sys.path.insert(0, os.path.dirname(HIER))
import fetch_feeds as F

NU = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
def it(n, cat, score, uur=2, also=0, dom=None, **kw):
    d = {"title": f"Story {n}", "url": f"https://{dom or f'site{n}.org'}/{n}", "src": f"Src{n}",
         "domain": dom or f"site{n}.org", "cat": cat, "score": score,
         "date": (NU - timedelta(hours=uur)).isoformat()}
    if also:
        d["also"] = [{"src": f"Outlet{n}-{k}", "url": f"https://o{k}.com/{n}", "title": "x"} for k in range(also)]
    d.update(kw)
    return d

items = [
    it(1, "who", 19),
    it(2, "who", 18),
    it(3, "who", 17),                       # derde WHO: valt af (max 2 per onderwerp)
    it(4, "news", 8, also=5),              # breed gedekt wint van hoge score
    it(5, "journal", 20),                  # los tijdschriftartikel: nooit
    it(6, "amr", 16, uur=40),               # te oud
    it(7, "eu", 15, lead="https://x"),      # lid van een bundel: niet zelf
    it(8, "policy", 14, dom="site1.org"),   # zelfde uitgever als 1: valt af
    it(9, "amr", 14),
    it(10, "global", 30, dom="nature.com"),   # onderzoeksartikel via een Alert: nooit
    it(11, "ntd", 6),                         # één outlet en te zwak: liever minder verhalen
]
keuze = F.kies_brief(items, NU)
titels = [k["title"] for k in keuze]
fout = []
if titels[0] != "Story 4": fout.append(f"breed gedekt verhaal niet bovenaan: {titels}")
for weg in ("Story 3", "Story 5", "Story 6", "Story 7", "Story 8", "Story 10", "Story 11"):
    if weg in titels: fout.append(f"{weg} had eruit moeten blijven")
if len(keuze) != 4: fout.append(f"verwacht 4 verhalen, kreeg {len(keuze)}: {titels}")
if not keuze[0]["why"].startswith("Covered by 6 outlets"): fout.append(f"waarom: {keuze[0]['why']}")
ebola = [it(20, "who", 25), it(21, "emerg", 24), it(22, "news", 23)]
for i, kop in zip(ebola, ("Ebola outbreak in DR Congo worsens as fighting spreads", "Violence slows Ebola response in DR Congo", "Cholera returns to Sudan camps")):
    i["title"] = kop
if [k["title"] for k in F.kies_brief(ebola, NU)] != [ebola[0]["title"], ebola[2]["title"]]: fout.append("zelfde ziekte en land staat er twee keer")
print("ALL OK" if not fout else "\n".join(fout))
sys.exit(1 if fout else 0)
