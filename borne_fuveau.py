#!/usr/bin/env python3
"""Mesure la disponibilité des prises CCS de la borne IZIVIA FAST - McDonald's Fuveau.

Source : base nationale IRVE dynamique (open data, transport.data.gouv.fr).
Aucun compte Izivia, aucune dépendance : Python 3.9+ suffit.

  python3 borne_fuveau.py                    relève toutes les 5 min, met à jour la page
  python3 borne_fuveau.py --une-fois         un seul relevé (pour cron)
  python3 borne_fuveau.py --rapport          reconstruit seulement la page
  python3 borne_fuveau.py --ntfy mon-sujet   notifie (ntfy.sh) quand le côté 1 se libère
"""
import argparse
import csv
import gzip
import html
import io
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

URL = "https://proxy.transport.data.gouv.fr/resource/consolidation-nationale-irve-dynamique"
PRISES = {                      # identifiant national -> nom affiché ; la 1re est la prise suivie
    "FRIZFEFAST14611": "Côté 1",
    "FRIZFEFAST14613": "Côté 2",
}
SUIVIE = next(iter(PRISES))
RESEAU = "FRIZF"                # sert à vérifier que le flux Izivia est bien vivant
PARIS = ZoneInfo("Europe/Paris")
TROU_MAX = 45 * 60              # au-delà, un changement d'état survenu entre 2 relevés est ambigu
SESSION_CACHEE = 7 * 60         # même état mais changement entre-temps : toléré sous ce délai
FLUX_PERIME = 45 * 60           # aucune prise Izivia n'a bougé depuis ce délai : flux figé
JOURS = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"]


# ---------- relevé ----------
def telecharger(url):
    req = urllib.request.Request(url, headers={
        "Accept-Encoding": "gzip", "User-Agent": "borne-fuveau/1.0 (usage personnel)"})
    with urllib.request.urlopen(req, timeout=60) as r:
        brut = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            brut = gzip.decompress(brut)
    return brut.decode("utf-8")


def epoch(texte):
    d = datetime.fromisoformat(texte.strip().replace("Z", "+00:00"))
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def lire_flux(texte, maintenant):
    """Renvoie {id: (etat, horodatage)} ; etat vaut libre, occupe ou inconnu."""
    trouvees, dernier = {}, 0.0
    for l in csv.DictReader(io.StringIO(texte)):
        pdc = l["id_pdc_itinerance"]
        if not pdc.startswith(RESEAU):
            continue
        try:
            h = epoch(l["horodatage"])
        except ValueError:
            continue
        if h <= maintenant + 60:
            dernier = max(dernier, h)
        if pdc in PRISES:
            ok = l["etat_pdc"] == "en_service" and l["occupation_pdc"] in ("libre", "occupe")
            trouvees[pdc] = (l["occupation_pdc"] if ok else "inconnu", h)
    if maintenant - dernier > FLUX_PERIME:
        trouvees = {p: ("inconnu", h) for p, (_, h) in trouvees.items()}
    return {p: trouvees.get(p, ("inconnu", maintenant)) for p in PRISES}


def ouvrir(chemin):
    db = sqlite3.connect(chemin)
    db.execute("CREATE TABLE IF NOT EXISTS releve"
               "(ts REAL, pdc TEXT, etat TEXT, depuis REAL, PRIMARY KEY(pdc, ts))")
    return db


def charger_historique(db, dossier):
    """Historique en texte (un fichier par mois), adapté à un dépôt Git."""
    for f in sorted(Path(dossier).glob("*.csv")):
        with open(f, encoding="utf-8", newline="") as flux:
            db.executemany("INSERT OR IGNORE INTO releve VALUES(?,?,?,?)",
                           [(float(t), p, e, float(d)) for t, p, e, d in csv.reader(flux)])


def ajouter_historique(dossier, maintenant, etats):
    Path(dossier).mkdir(parents=True, exist_ok=True)
    mois = datetime.fromtimestamp(maintenant, timezone.utc).strftime("%Y-%m")
    with open(Path(dossier) / f"{mois}.csv", "a", encoding="utf-8", newline="") as flux:
        csv.writer(flux, lineterminator="\n").writerows(
            (round(maintenant), p, e, round(h)) for p, (e, h) in etats.items())


def relever(db, args):
    maintenant = time.time()
    etats = lire_flux(telecharger(args.url), maintenant)
    avant = db.execute("SELECT etat FROM releve WHERE pdc=? ORDER BY ts DESC LIMIT 1",
                       (SUIVIE,)).fetchone()
    with db:
        db.executemany("INSERT INTO releve VALUES(?,?,?,?)",
                       [(maintenant, p, e, h) for p, (e, h) in etats.items()])
    if args.historique:
        ajouter_historique(args.historique, maintenant, etats)
    print(f"{datetime.now(PARIS):%d/%m %H:%M}  " + "  ".join(
        f"{PRISES[p]} : {e} depuis {datetime.fromtimestamp(h, PARIS):%d/%m %H:%M}"
        for p, (e, h) in etats.items()), flush=True)
    if args.ntfy and avant and avant[0] == "occupe" and etats[SUIVIE][0] == "libre":
        debut, fin = map(int, args.heures.split("-"))
        if debut <= datetime.now(PARIS).hour < fin:
            corps = f"{PRISES[SUIVIE]} vient de se libérer (borne McDonald's Fuveau)"
            urllib.request.urlopen(urllib.request.Request(
                f"https://ntfy.sh/{args.ntfy}", data=corps.encode()), timeout=20).close()


# ---------- calcul ----------
def segments(releves):
    """Transforme les relevés [(ts, etat, depuis)] en périodes [debut, fin, etat].

    `depuis` est l'heure du dernier changement d'état : les transitions sont donc
    placées à la bonne minute, pas à l'heure du relevé."""
    s = []

    def ajouter(a, b, e):
        if b <= a:
            return
        if s and s[-1][2] == e and s[-1][1] >= a:
            s[-1][1] = b
        else:
            s.append([a, b, e])

    for (ta, ea, ha), (tb, eb, hb) in zip(releves, releves[1:]):
        if "inconnu" in (ea, eb):
            ajouter(ta, tb, "inconnu")
        elif hb == ha and ea == eb:
            ajouter(ta, tb, ea)
        elif ea != eb and hb < ta:              # publié en retard : on corrige le passé
            while s and s[-1][0] >= hb:
                s.pop()
            if s:
                s[-1][1] = min(s[-1][1], hb)
            ajouter(max(hb, releves[0][0]), tb, eb)
        elif ea == eb and tb - ta > SESSION_CACHEE:   # un aller-retour a eu lieu entre les deux
            coupe = min(max(hb, ta), tb)
            ajouter(ta, coupe, "inconnu")
            ajouter(coupe, tb, eb)
        elif tb - ta <= TROU_MAX:
            coupe = min(max(hb, ta), tb)
            ajouter(ta, coupe, ea)
            ajouter(coupe, tb, eb)
        else:                                   # trou dans les relevés : on ne devine pas
            coupe = min(max(hb, ta), tb)
            ajouter(ta, coupe, "inconnu")
            ajouter(coupe, tb, eb)
    return s


def grille(segs):
    """{(jour, heure): [secondes libres, secondes connues]} en heure de Paris."""
    g = {(j, h): [0.0, 0.0] for j in range(7) for h in range(24)}
    for a, b, e in segs:
        if e == "inconnu":
            continue
        while a < b:
            fin = min(b, (a // 3600 + 1) * 3600)
            d = datetime.fromtimestamp(a, PARIS)
            c = g[d.weekday(), d.hour]
            c[1] += fin - a
            if e == "libre":
                c[0] += fin - a
            a = fin
    return g


# ---------- page ----------
def couleur(p):
    """Rouge brique (jamais libre) -> crème -> bleu (toujours libre) ; lisible par les daltoniens."""
    bas, mil, haut = (196, 78, 40), (245, 238, 222), (28, 98, 176)
    x, y, k = (bas, mil, p * 2) if p < .5 else (mil, haut, p * 2 - 1)
    r = [round(u + (v - u) * k) for u, v in zip(x, y)]
    return f"rgb({r[0]},{r[1]},{r[2]})", ("#fff" if p < .2 or p > .78 else "#1b2333")


def duree(s):
    m = round(s / 60)
    return f"{m} min" if m < 60 else f"{m // 60} h {m % 60:02d}" if m < 2880 else f"{m // 1440} j"


def bloc(pdc, releves):
    nom = PRISES[pdc]
    if not releves:
        return f"<section><h2>{nom}</h2><p>Aucun relevé pour l'instant.</p></section>"
    segs = segments(releves)
    g = grille(segs)
    libre, connu = (sum(c[i] for c in g.values()) for i in (0, 1))
    ts, etat, depuis = releves[-1]
    mot = {"libre": "Libre", "occupe": "Occupé", "inconnu": "État inconnu"}[etat]
    entier = [b - a for i, (a, b, e) in enumerate(segs) if e == "occupe" and 0 < i < len(segs) - 1
              and segs[i - 1][2] == segs[i + 1][2] == "libre"]
    infos = [f"<b>{100 * libre / connu:.0f} %</b> du temps libre" if connu else "Mesure en cours",
             f"<b>{duree(connu)}</b> mesurées"]
    if entier:
        infos.append(f"<b>{duree(sorted(entier)[len(entier) // 2])}</b> d'occupation médiane"
                     f" ({len(entier)} charges)")
    lignes = []
    for j in range(7):
        cases = []
        for h in range(24):
            l, c = g[j, h]
            if c < 1200:
                cases.append(f'<td class="vide" title="{JOURS[j]} {h} h : pas assez de mesures"></td>')
            else:
                fond, encre = couleur(l / c)
                cases.append(f'<td style="background:{fond};color:{encre}" title="{JOURS[j]} {h} h : '
                             f'libre {100 * l / c:.0f} % de {duree(c)} mesurées">{100 * l / c:.0f}</td>')
        lignes.append(f"<tr><th>{JOURS[j]}</th>{''.join(cases)}</tr>")
    tete = "".join(f"<th>{h}</th>" for h in range(24))
    quand = "" if etat == "inconnu" else f" depuis {duree(ts - depuis)}"
    return (f'<section><h2>{html.escape(nom)} <span class="{etat}">{mot}{quand}</span></h2>'
            f'<p class="infos">{" · ".join(infos)}</p><div class="large"><table>'
            f"<tr><th></th>{tete}</tr>{''.join(lignes)}</table></div></section>")


def rapport(db, chemin):
    donnees = {p: db.execute("SELECT ts, etat, depuis FROM releve WHERE pdc=? ORDER BY ts",
                             (p,)).fetchall() for p in PRISES}
    fin = max((r[-1][0] for r in donnees.values() if r), default=time.time())
    page = f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="300">
<title>Borne de Fuveau</title><style>
body{{font:16px/1.5 system-ui,sans-serif;color:#1b2333;background:#fff;max-width:1000px;margin:0 auto;padding:24px 16px}}
h1{{font-size:26px;margin:0}} h2{{font-size:20px;margin:36px 0 4px}} p{{margin:4px 0 12px}}
h2 span{{font-size:15px;font-weight:600;padding:3px 10px;border-radius:6px;margin-left:8px;white-space:nowrap}}
.libre{{background:#d9e8f8;color:#134a88}} .occupe{{background:#f8dfd4;color:#8c3213}} .inconnu{{background:#e8e8ea}}
.large{{overflow-x:auto}} table{{border-collapse:separate;border-spacing:2px;min-width:760px;width:100%;font-size:12px}}
td{{height:32px;text-align:center;border-radius:3px}} td.vide{{background:#f0f0f2}} th{{font-weight:500;color:#5a6275}}
.note{{color:#5a6275;font-size:14px;margin-top:28px}}</style></head><body>
<h1>Borne McDonald's Fuveau, prises CCS 150 kW</h1>
<p>Dernier relevé le {datetime.fromtimestamp(fin, PARIS):%d/%m/%Y à %H:%M}</p>
{''.join(bloc(p, r) for p, r in donnees.items())}
<p class="note">Chaque case donne le pourcentage du temps où la prise était libre, par jour et heure de Paris.
Case grise : moins de 20 minutes mesurées. Une case devient fiable après 3 ou 4 semaines.<br>
Source : base nationale IRVE dynamique, transport.data.gouv.fr.</p></body></html>"""
    Path(chemin).write_text(page, encoding="utf-8")


def main():
    ici = Path(__file__).resolve().parent
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--une-fois", action="store_true")
    a.add_argument("--rapport", action="store_true")
    a.add_argument("--minutes", type=float, default=5, help="intervalle entre relevés (5)")
    a.add_argument("--ntfy", help="sujet ntfy.sh ; choisissez un nom difficile à deviner")
    a.add_argument("--heures", default="0-24", help="plage des notifications, ex. 8-20")
    a.add_argument("--base", default=ici / "borne_fuveau.db")
    a.add_argument("--historique", help="dossier de fichiers CSV à utiliser à la place de la base")
    a.add_argument("--page", default=ici / "borne_fuveau.html")
    a.add_argument("--url", default=URL, help=argparse.SUPPRESS)
    args = a.parse_args()
    db = ouvrir(":memory:" if args.historique else args.base)
    if args.historique:
        charger_historique(db, args.historique)
    while True:
        erreur = None
        if not args.rapport:
            try:
                relever(db, args)
            except Exception as e:      # réseau coupé, flux en panne : on réessaie au tour suivant
                erreur = e
                print(f"{datetime.now(PARIS):%d/%m %H:%M}  relevé manqué : {e}", file=sys.stderr, flush=True)
        rapport(db, args.page)
        if args.rapport or args.une_fois:
            return 1 if erreur else 0
        time.sleep(args.minutes * 60)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
