#!/usr/bin/env python3
"""Génère statiquement l'onglet Engagés de la map depuis SCOUT.

Pourquoi statique : la page est publique. Tant qu'elle appelait `list_map_committed`
en direct, elle embarquait la clé publishable et laissait n'importe qui rejouer la
RPC pour obtenir la liste complète des engagés. On fige donc les données à la
génération, sur le poste de Nico, et la page publiée ne fait plus aucune requête
Supabase pour cet onglet.

Garde-fou de statut : la RPC `public.list_map_committed()` porte
`WHERE a.status = 'committed'` **en dur, côté serveur** — ni `in_creation`, ni
`available`, ni `archived` ne peuvent en sortir. Ce script ne relâche pas ce filtre
et n'a aucun moyen de l'élargir : il ne sait pas interroger `athletes`.
Il refuse malgré tout de générer si le résultat sort des bornes attendues (voir
BORNES ci-dessous), pour qu'une RPC modifiée à notre insu ne passe pas en silence.

Usage :
    python3 scripts/generate-incoming.py            # écrit index.html
    python3 scripts/generate-incoming.py --dry-run  # affiche sans écrire

Après exécution, relire le diff avant de pousser.
"""

import argparse
import json
import os
import re
import sys
import urllib.request
from datetime import date
from pathlib import Path

RPC = "https://bfxhruvkzidvznsyyryp.supabase.co/rest/v1/rpc/list_map_committed"
# Clé *publishable* (anon) de SCOUT — aucune clé en dur dans le repo (règle du 18/12/2026).
# Lue depuis l'env SCOUT_PUBLISHABLE_KEY, sinon ~/Documents/secrets/usap/scout-publishable-key.
# C'est volontairement la clé anon : ce script doit tourner sans accès privilégié. Il refuse
# toute autre clé (service_role / secret) pour ne jamais tourner avec plus de droits.
KEY_FILE = Path.home() / "Documents" / "secrets" / "usap" / "scout-publishable-key"


def load_key():
    key = os.environ.get("SCOUT_PUBLISHABLE_KEY", "").strip()
    if not key and KEY_FILE.is_file():
        key = KEY_FILE.read_text(encoding="utf-8").strip()
    if not key:
        sys.exit(f"❌ clé SCOUT absente : définir SCOUT_PUBLISHABLE_KEY ou créer {KEY_FILE}")
    if not key.startswith("sb_publishable_"):
        sys.exit("❌ la clé fournie n'est pas une clé publishable (sb_publishable_…) — refusé")
    return key

# BORNES de vraisemblance. Un effondrement (RPC cassée, filtre élargi, table vidée)
# doit arrêter la génération plutôt que publier une liste absurde.
MIN_ROWS, MAX_ROWS = 15, 120

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "index.html"

# NJCAA et JUCO désignent la même division côté map ; même table que loadLiveCommitted.
DIVMAP = {"D1": "D1", "D2": "D2", "D3": "D3", "NAIA": "NAIA", "JUCO": "JUCO", "NJCAA": "JUCO"}

# `universities.state` est renseignée tantôt en code à 2 lettres, tantôt en nom
# complet. La map affiche un code. On normalise ici sans jamais inventer : un état
# absent reste "?", exactement comme le faisait le chargement live.
STATE_CODES = {
    "alabama": "AL", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL",
    "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL",
    "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY",
    "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA",
    "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO",
    "montana": "MT", "nebraska": "NE", "nevada": "NV", "new hampshire": "NH",
    "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI",
    "south carolina": "SC", "south dakota": "SD", "tennessee": "TN",
    "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA",
    "washington": "WA", "west virginia": "WV", "wisconsin": "WI",
    "wyoming": "WY", "district of columbia": "DC",
}


def fetch():
    key = load_key()
    req = urllib.request.Request(
        RPC, data=b"{}",
        headers={"apikey": key, "Authorization": "Bearer " + key,
                 "Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def norm_state(raw):
    if not raw:
        return "?"
    raw = raw.strip()
    if len(raw) == 2:
        return raw.upper()
    return STATE_CODES.get(raw.lower(), "?")


def iclass_of(row):
    """La saison de signature telle quelle, `Spring AAAA` compris.

    Corrigé le 28/12/2026 : la version précédente transformait `Spring AAAA` en
    `Fall AAAA-1` (reprise de l'ancien loadLiveCommitted). Depuis le 18/12/2026
    (053da3e), la map gère elle-même les arrivées Spring (active dès janvier) et
    a une puce de filtre « Spring 2027 » : la conversion avançait l'arrivée à août
    et vidait ce filtre (Andreas Brun, Sacha Molino)."""
    return (row.get("signing_season") or "").strip()


def photo_of(row):
    """La map sert les photos via la fonction edge `athlete-photo`, pas via l'URL
    de storage : la policy du bucket n'est pas publique. On ne garde donc que le
    chemin après `athlete-images/`."""
    p = (row.get("photo") or "").strip()
    if not p:
        return None
    marker = "/athlete-images/"
    if marker in p:
        return p.split(marker, 1)[1].split("?", 1)[0]
    return None


def js(s):
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def num(x):
    """Évite les 32.7300000000001 et les .0 inutiles."""
    f = float(x)
    return str(int(f)) if f == int(f) else repr(round(f, 6))


def build(rows, existing_schools, existing_commit):
    players, schools, commits, warnings = [], {}, {}, []
    seen = set()

    for row in sorted(rows, key=lambda r: (r.get("signing_season") or "",
                                           r.get("last_name") or "",
                                           r.get("first_name") or "")):
        name = f"{(row.get('first_name') or '').strip()} {(row.get('last_name') or '').strip()}".strip()
        uni_raw = row.get("university") or ""
        uni = uni_raw.strip()

        if not name or not uni:
            warnings.append(f"ignoré (nom ou fac manquant) : {name or '(sans nom)'!r}")
            continue
        if uni_raw != uni:
            warnings.append(f"espace parasite dans la fac, corrigé : {uni_raw!r} -> {uni!r} ({name})")
        if name in seen:
            warnings.append(f"doublon ignoré : {name}")
            continue
        seen.add(name)

        lat, lng = row.get("uni_lat"), row.get("uni_lng")
        if lat is None or lng is None:
            # Sans coordonnées le joueur n'est plaçable sur aucune carte : l'ancien
            # code le laissait tomber en silence (filter(p=>SCHOOLS[p.university])).
            # Ici on le dit.
            warnings.append(f"ÉCARTÉ, fac sans coordonnées dans SCOUT : {uni} ({name})")
            continue

        if uni not in existing_schools and uni not in schools:
            div = DIVMAP.get(row.get("uni_division") or "", row.get("uni_division") or "?")
            gov = "NAIA" if div == "NAIA" else "NJCAA" if div == "JUCO" else "NCAA"
            schools[uni] = {"state": norm_state(row.get("uni_state")), "div": div,
                            "gov": gov, "lat": lat, "lng": lng}
            if schools[uni]["state"] == "?":
                warnings.append(f"état inconnu pour {uni} — à renseigner dans SCOUT (universities.state)")

        entry = {"name": name, "sex": row.get("sex") or "", "country": row.get("country") or "France",
                 "iclass": iclass_of(row), "university": uni, "star": row.get("star_rating")}
        if entry["star"] is None:
            entry["star"] = row.get("star")
        ph = photo_of(row)
        if ph:
            entry["photo"] = ph
            if ph.startswith("temp/"):
                warnings.append(f"photo encore dans temp/ : {name} — à reclasser sous son id dans SCOUT")
        else:
            warnings.append(f"sans photo : {name}")
        if not entry["iclass"]:
            warnings.append(f"saison de signature vide : {name}")
        players.append(entry)

        cd = (row.get("commit_date") or "").strip()
        if cd and name not in existing_commit:
            rank = (row.get("fr_rank_at_commit") or "").strip()
            commits[name] = {"date": cd,
                             "rank": int(rank) if rank.isdigit() else None}

    return players, schools, commits, warnings


def render_players(players):
    out = ["let INCOMING_PLAYERS = [",
           "  // <<<GEN:INCOMING — généré par scripts/generate-incoming.py, ne pas éditer à la main",
           f"  // Source : RPC list_map_committed (status='committed' uniquement) — {date.today().isoformat()}",
           f"  // {len(players)} engagés"]
    for p in players:
        bits = [f"name:{js(p['name'])}", f"sex:{js(p['sex'])}", f"country:{js(p['country'])}",
                f"iclass:{js(p['iclass'])}", f"university:{js(p['university'])}",
                f"star:{p['star'] if p['star'] is not None else 'null'}"]
        if p.get("photo"):
            bits.append(f"photo:`${{SP}}/{p['photo']}`")
        out.append("  {" + ", ".join(bits) + "},")
    out.append("  // >>>GEN:INCOMING")
    out.append("];")
    return "\n".join(out)


def render_dict_block(tag, entries, fmt):
    out = [f"  // <<<GEN:{tag} — généré par scripts/generate-incoming.py, ne pas éditer à la main"]
    for k, v in sorted(entries.items()):
        out.append("  " + fmt(k, v))
    out.append(f"  // >>>GEN:{tag}")
    return "\n".join(out)


def splice_into_dict(text, tag, block, dict_name):
    """Remplace un bloc déjà généré, ou l'insère la 1re fois juste avant l'accolade
    fermante du littéral `const <dict_name> = { … };`."""
    pat = re.compile(rf"^  // <<<GEN:{tag}\b.*?^  // >>>GEN:{tag}\n", re.S | re.M)
    if pat.search(text):
        return pat.sub(block + "\n", text, count=1)

    m = re.search(rf"^const {dict_name} = \{{.*?^\}};", text, re.S | re.M)
    if not m:
        sys.exit(f"❌ littéral `const {dict_name} = {{ … }};` introuvable dans index.html")
    close = m.end() - len("};")          # position de l'accolade fermante
    head = text[:close]

    # La dernière entrée du dict n'a pas forcément de virgule finale (c'est le cas de
    # COMMIT_DATA). Sans ce rattrapage, le bloc inséré colle à elle et casse le script
    # entier — « Uncaught SyntaxError: Unexpected string », page blanche.
    stripped = head.rstrip()
    if stripped and stripped[-1] not in ",{":
        head = stripped + ",\n"

    return head + block + "\n" + text[close:]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    rows = fetch()
    if not isinstance(rows, list):
        sys.exit(f"❌ réponse RPC inattendue : {type(rows).__name__}")
    if not (MIN_ROWS <= len(rows) <= MAX_ROWS):
        sys.exit(f"❌ {len(rows)} engagés renvoyés, hors bornes [{MIN_ROWS}..{MAX_ROWS}] — "
                 "génération refusée. Vérifier la RPC et SCOUT avant de forcer.")

    src = INDEX.read_text(encoding="utf-8")
    existing_schools = set(re.findall(r'^\s*"([^"]+)":\s*\{state:', src, re.M))
    commit_blk = re.search(r"const COMMIT_DATA = \{(.*?)\n\};", src, re.S).group(1)
    existing_commit = set(re.findall(r'"([^"]+)":\s*\{date:', commit_blk))

    players, schools, commits, warnings = build(rows, existing_schools, existing_commit)
    print(f"  {len(rows)} lignes SCOUT -> {len(players)} engagés générés")
    print(f"  {len(schools)} école(s) à ajouter, {len(commits)} entrée(s) COMMIT_DATA")
    if warnings:
        print(f"\n  ⚠️  {len(warnings)} point(s) de données à regarder :")
        for w in warnings:
            print("     -", w)

    out = re.sub(r"^let INCOMING_PLAYERS = \[.*?^\];", render_players(players), src,
                 count=1, flags=re.S | re.M)
    if out == src:
        sys.exit("❌ bloc INCOMING_PLAYERS introuvable dans index.html")

    if schools:
        blk = render_dict_block("SCHOOLS", schools, lambda k, v:
            f'{js(k)}: {{state:"{v["state"]}", div:"{v["div"]}", gov:"{v["gov"]}", '
            f'lat:{num(v["lat"])}, lng:{num(v["lng"])}}},')
        out = splice_into_dict(out, "SCHOOLS", blk, "SCHOOLS")

    if commits:
        blk = render_dict_block("COMMIT", commits, lambda k, v:
            f'{js(k)}: {{date:"{v["date"]}", rank:{v["rank"] if v["rank"] is not None else "null"}, '
            f'aug_prior:null, aug_start:null}},')
        out = splice_into_dict(out, "COMMIT", blk, "COMMIT_DATA")

    if args.dry_run:
        print("\n  --dry-run : index.html inchangé")
        return
    INDEX.write_text(out, encoding="utf-8")
    print("\n  ✅ index.html réécrit — relire le diff avant de pousser")


if __name__ == "__main__":
    main()
