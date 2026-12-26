#!/usr/bin/env python3
"""Collecte les locations publiées par Foncia, Citya et Orpi sur leurs propres sites.

Usage :
    python3 scripts/collecter_agences.py [--config config.md] [--sortie agences.json]

Lit les critères dans config.md, écrit une liste JSON au format de update_tracker.py
(par défaut : [DOSSIER_RECHERCHE]/agences.json). Bibliothèque standard uniquement.

Règles de conduite, à conserver :
  - robots.txt relu à chaque run ; toute URL interdite est sautée ;
  - une requête toutes les PAUSE secondes, MAX_REQUETES par site ;
  - User-Agent honnête, aucun contournement : au premier refus (401, 403, 429, 503, CAPTCHA),
    le site est abandonné pour ce run ;
  - seuls le lien et les faits utiles sont gardés (ni photo, ni texte de l'annonce) ;
  - sites volontairement absents car leurs CGU interdisent l'extraction :
    lesiteimmo.com, Laforêt, Leboncoin. Utiliser leurs alertes email.
"""

import argparse
import html
import json
import pathlib
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from urllib.parse import urljoin, urlsplit

AGENT = "Loc-Hunt/1.0 (veille locative personnelle)"
PAUSE = 3
MAX_REQUETES = 25
TOLERANCE = 150  # dépassement de loyer accepté en priorité Low (voir skill.md)

# Pages par commune (clé = nom normalisé). Citya n'a pas de page pour les communes absentes ici.
PAGES_CITYA = {
    "nice": [f"t{n}/nice-06088" for n in range(1, 9)],
    "menton": ["menton-06500"],
    "roquebrunecapmartin": ["roquebrune-cap-martin-06190"],
    "capdail": ["cap-dail-06320"],
    "laturbie": ["la-turbie-06320"],
    "latrinite": ["la-trinite-06340"],
}
PAGES_FONCIA = {
    "nice": ["nice-06/appartement", "nice-06/maison"],
    "menton": ["menton-06500"],
    "beausoleil": ["beausoleil-06240"],
    "roquebrunecapmartin": ["roquebrune-cap-martin-06190"],
    "capdail": ["cap-d-ail-06320"],
    "laturbie": ["la-turbie-06320"],
    "latrinite": ["la-trinite-06340"],
    "villefranchesurmer": ["villefranche-sur-mer-06230"],
    "beaulieusurmer": ["beaulieu-sur-mer-06310"],
    "eze": ["eze-06360"],
}
COURTE_DUREE = re.compile(
    r"saisonni|location de vacances|courte dur[ée]e|bail mobilit[ée]|meubl[ée] de tourisme|"
    r"septembre [àa] (?:mai|juin)", re.I)


class SiteRefuse(Exception):
    """Le site refuse l'accès automatique : on s'arrête là pour ce run."""


# ---------- outils ----------

def norm(texte):
    texte = unicodedata.normalize("NFKD", str(texte)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", texte.lower())


def nombre(texte):
    """'1 713,10 €' -> 1713.1 ; None si aucun nombre."""
    m = re.search(r"\d[\d\s\u00a0\u202f]*(?:[.,]\d+)?", str(texte))
    return float(re.sub(r"\s", "", m.group()).replace(",", ".")) if m else None


def texte_brut(page):
    page = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", page)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page))).strip()


def blocs_json(page):
    for bloc in re.findall(r"(?is)<script[^>]*ld\+json[^>]*>(.*?)</script>", page):
        try:
            yield json.loads(bloc)
        except ValueError:
            continue


def lire_config(chemin):
    conf = {}
    for ligne in pathlib.Path(chemin).read_text(encoding="utf-8").splitlines():
        m = re.match(r"([A-Z][A-Z_]+)=(.*)", ligne)
        if m:
            conf[m.group(1)] = re.split(r"\s+#", m.group(2))[0].strip()
    return conf


def lire_criteres(conf):
    def zones(cle):
        return {norm(n) for n in re.findall(r"([^,()]+)\([^)]*\)", conf.get(cle, ""))}
    manquants = [c for c in ("PIECES_MIN", "DPE_ACCEPTES", "LOYER_MAX", "ZONES_PRIORITAIRES")
                 if not conf.get(c)]
    if manquants:
        sys.exit("config.md incomplet, clés manquantes : " + ", ".join(manquants))
    return {
        "pieces": int(conf["PIECES_MIN"]),
        "dpe": set(re.findall(r"\b[A-G]\b", conf["DPE_ACCEPTES"].upper())),
        "loyer": float(conf["LOYER_MAX"]),
        "loyer_hc": float(conf.get("LOYER_MAX_HORS_CHARGES") or conf["LOYER_MAX"]),
        "prioritaires": zones("ZONES_PRIORITAIRES"),
        "secondaires": zones("ZONES_SECONDAIRES"),
    }


# ---------- accès réseau ----------

def regles_robots(texte):
    """Règles (autorise, motif) du groupe 'User-agent: *'."""
    regles, agents, en_tete = [], [], False
    for ligne in texte.splitlines():
        cle, sep, val = ligne.split("#")[0].partition(":")
        cle, val = cle.strip().lower(), val.strip()
        if not sep:
            continue
        if cle == "user-agent":
            agents = agents + [val] if en_tete else [val]
            en_tete = True
            continue
        en_tete = False
        if cle in ("allow", "disallow") and val and "*" in agents:
            regles.append((cle == "allow", val))
    return regles


def autorise(regles, url):
    p = urlsplit(url)
    chemin = (p.path or "/") + (f"?{p.query}" if p.query else "")
    meilleur = (-1, True)
    for ok, motif in regles:
        rx = re.escape(motif).replace(r"\*", ".*")
        rx = rx[:-2] + "$" if rx.endswith(r"\$") else rx
        if re.match(rx, chemin):
            meilleur = max(meilleur, (len(motif), ok))
    return meilleur[1]


class Client:
    def __init__(self, base):
        self.base, self.n, self.regles = base, 0, []
        self.regles = regles_robots(self._get(base + "/robots.txt"))

    def _get(self, url):
        if self.n >= MAX_REQUETES:
            raise SiteRefuse(f"limite de {MAX_REQUETES} requêtes atteinte, run incomplet")
        if self.n:
            time.sleep(PAUSE)
        self.n += 1
        try:
            req = urllib.request.Request(url, headers={"User-Agent": AGENT})
            with urllib.request.urlopen(req, timeout=30) as rep:
                page = rep.read().decode("utf-8", "replace")
                final = rep.geturl()
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return ""
            raise SiteRefuse(f"HTTP {e.code}") from e
        except OSError as e:
            raise SiteRefuse(f"réseau : {e}") from e
        if len(page) < 30000 and re.search(r"captcha|just a moment|datadome", page, re.I):
            raise SiteRefuse("vérification anti-robot")
        # Une commune inconnue redirige parfois vers la liste nationale : on ignore.
        return page if urlsplit(final).path.rstrip("/") == urlsplit(url).path.rstrip("/") else ""

    def lire(self, url):
        return self._get(url) if autorise(self.regles, url) else ""


# ---------- lecture des pages (fonctions pures, testées hors ligne) ----------

def liste_citya(page):
    for bloc in blocs_json(page):
        for o in bloc.get("itemListElement", []) if isinstance(bloc, dict) else []:
            bien = o.get("itemOffered") or {}
            if bien.get("@type") not in ("Apartment", "House", "SingleFamilyResidence"):
                continue
            nom, adr = bien.get("name", ""), bien.get("address", {})
            p = re.search(r"(\d+) pièce", nom)
            s = re.search(r"de ([\d.,]+) ?m²", nom)
            yield {"titre": nom, "url": o.get("url", ""), "loyer": o.get("price"),
                   "pieces": int(p.group(1)) if p else None,
                   "surface": nombre(s.group(1)) if s else None,
                   "commune": adr.get("addressLocality", ""), "code_postal": adr.get("postalCode", ""),
                   "type": "Maison" if bien["@type"] != "Apartment" else "Appartement"}


def fiche_citya(page):
    d = {}
    for bloc in blocs_json(page):
        offre = bloc.get("mainEntity") if isinstance(bloc, dict) else None
        if not isinstance(offre, dict):
            continue
        d["disponible"] = offre.get("availabilityStarts", "")
        d["contact"] = (offre.get("offeredBy") or {}).get("name", "")
        d["pieces"] = (offre.get("itemOffered") or {}).get("numberOfRooms")
        for prix in offre.get("priceSpecification") or []:
            if "charges comprises" in prix.get("description", ""):
                d["loyer"], d["cc"] = prix.get("price"), True
        d["description"] = bloc.get("description", "")
    m = re.search(r"Diagnostic de performance énergétique, classe ([A-G])\b", page)
    d["dpe"] = m.group(1) if m else ""
    return {k: v for k, v in d.items() if v not in (None, "")}


def liste_foncia(page):
    for carte in page.split("<app-annonce-card")[1:]:
        lien = re.search(r'href="(/location/[^"]+/(appartement|maison)[^"/]*/\d+\.htm)"', carte)
        if not lien:
            continue  # parking, local commercial
        t = re.search(r'(?s)foncia-card-title-big[^>]*>(.*?)</a>', carte)
        titre = texte_brut(t.group(1)) if t else ""
        prix = re.search(r'(?s)foncia-card-price[^>]*>(.*?)</p>', carte)
        prix = texte_brut(prix.group(1)) if prix else ""
        lieu = re.search(r'foncia-card-place[^>]*>\s*([^<(]+?)\s*\((\d{5})\)', carte)
        dpe = re.search(r'dpe-class-([A-G])\b', carte)
        p = re.search(r"(\d+) pièce", titre + " " + (re.search(r'alt="([^"]*)"', carte) or [""])[0])
        s = re.search(r"([\d.,]+) ?m²", titre)
        yield {"titre": titre, "url": urljoin("https://fr.foncia.com", lien.group(1)),
               "loyer": nombre(prix), "cc": True if re.search(r"\bCC\b", prix) else None,
               "pieces": int(p.group(1)) if p else None, "surface": nombre(s.group(1)) if s else None,
               "commune": html.unescape(lieu.group(1)) if lieu else "",
               "code_postal": lieu.group(2) if lieu else "", "dpe": dpe.group(1) if dpe else "",
               "type": lien.group(2).capitalize()}


def fiche_foncia(page):
    d, brut = {}, texte_brut(page)
    for bloc in blocs_json(page):
        if isinstance(bloc, dict) and bloc.get("numberOfRooms"):
            d["pieces"], d["description"] = bloc["numberOfRooms"], bloc.get("description", "")
    m = re.search(r"Loyer charges comprises ([\d\s.,\u00a0\u202f]+) ?€", brut)
    if m:
        d["loyer"], d["cc"] = nombre(m.group(1)), True
    m = re.search(r"Disponible le (\d{2}/\d{2}/\d{4})", brut)
    if m:
        d["disponible"] = m.group(1)
    d["contact"] = "Foncia"
    return d


def liste_orpi(plan):
    motif = r"https://www\.orpi\.com/annonce-location-(appartement|maison)-t(\d+)-([a-z0-9-]+?)-(\d{5})-[^<\s]+"
    for m in re.finditer(motif, plan):
        yield {"titre": f"{m.group(1).capitalize()} T{m.group(2)} {m.group(3).replace('-', ' ').title()}",
               "url": m.group(0), "loyer": None, "pieces": int(m.group(2)), "surface": None,
               "commune": m.group(3).replace("-", " ").title(), "code_postal": m.group(4),
               "type": m.group(1).capitalize()}


def fiche_orpi(page):
    d, brut = {"contact": "Orpi"}, texte_brut(page)
    m = re.search(r"<title>(.*?)</title>", page, re.S)
    titre = html.unescape(m.group(1)) if m else ""
    m = re.search(r"([\d.,]+) m²", titre)
    if m:
        d["surface"] = nombre(m.group(1))
    m = re.search(r",\s*(\d[\d\s\u00a0\u202f]*(?:,\d+)?)\s*€", titre)
    if m:
        d["loyer"] = nombre(m.group(1))
    if re.search(r"/mois\s+Charges comprises", brut):
        d["cc"] = True
    echelle = re.search(r'(?s)<ul class="c-dpe\s*">(.*?)</ul>', page)
    m = re.search(r'(?s)c-dpe__index--active"?>\s*([A-G])\b', echelle.group(1)) if echelle else None
    d["dpe"] = m.group(1) if m else ""
    m = re.search(r"L'avis de l'agent(.*?)Mentions légales et barèmes", brut)
    d["description"] = m.group(1) if m else ""
    return d


# ---------- tri ----------

def motif_rejet(b, c):
    """Raison du rejet, ou None. Une donnée absente ne fait jamais rejeter."""
    commune = norm(b.get("commune", ""))
    if commune not in c["prioritaires"] | c["secondaires"]:
        return "hors zone"
    if b.get("pieces") and b["pieces"] < c["pieces"]:
        return "pièces"
    plafond = c["loyer_hc"] if b.get("cc") is False else c["loyer"]
    if b.get("loyer") and b["loyer"] > plafond + TOLERANCE:
        return "loyer"
    if b.get("dpe") and b["dpe"] not in c["dpe"] and commune != "monaco":
        return "DPE"
    texte = b.get("titre", "") + " " + b.get("description", "")
    if commune in ("nice", "latrinite") and re.search(r"\bariane\b", texte, re.I):
        return "zone à éviter"
    if COURTE_DUREE.search(texte):
        return "courte durée"
    return None


def finaliser(b, c, plateforme):
    commune, notes = norm(b["commune"]), []
    if not b.get("pieces"):
        notes.append("nombre de pièces à vérifier")
    if not b.get("loyer"):
        notes.append("loyer à vérifier")
    if not b.get("cc"):
        notes.append("vérifier montant des charges")
    if not b.get("dpe"):
        notes.append("Monaco : pas de DPE français" if commune == "monaco" else "DPE à vérifier")
    bloquant = [n for n in notes if not n.startswith("Monaco")]
    if b.get("loyer") and b["loyer"] > c["loyer"]:
        priorite = "Low"
        notes.append("léger dépassement")
    elif commune in c["prioritaires"] and not bloquant:
        priorite = "High"
    else:
        priorite = "Medium"
    return {"titre": b["titre"], "plateforme": plateforme, "url": b["url"], "commune": b["commune"],
            "code_postal": b["code_postal"], "loyer": b.get("loyer") or "",
            "charges_comprises": "Oui" if b.get("cc") else "Inconnu", "surface": b.get("surface") or "",
            "type": f"{b['type']} T{b['pieces']}" if b.get("pieces") else b["type"],
            "meuble": "Inconnu", "disponible": b.get("disponible", ""), "dpe": b.get("dpe", ""),
            "contact": b.get("contact", ""), "notes": ", ".join(notes), "priorite": priorite}


# ---------- sites ----------

def biens_citya(client, c):
    for commune, pages in PAGES_CITYA.items():
        if commune not in c["prioritaires"] | c["secondaires"]:
            continue
        for p in pages:
            t = re.match(r"t(\d+)/", p)
            if t and int(t.group(1)) < c["pieces"]:
                continue
            yield from liste_citya(client.lire(f"{client.base}/annonces/location/{p}"))


def biens_foncia(client, c):
    for commune, pages in PAGES_FONCIA.items():
        if commune not in c["prioritaires"] | c["secondaires"]:
            continue
        for p in pages:
            url = f"{client.base}/location/{p}"
            page = client.lire(url)
            yield from liste_foncia(page)
            n = 2
            while f'href="/location/{p}/page-{n}"' in page and n <= 6:
                page = client.lire(f"{url}/page-{n}")
                yield from liste_foncia(page)
                n += 1


def biens_orpi(client, _c):
    yield from liste_orpi(client.lire(f"{client.base}/sitemap-biens-a-louer.xml"))


SITES = {
    "foncia": ("Foncia", "https://fr.foncia.com", biens_foncia, fiche_foncia),
    "citya": ("Citya", "https://www.citya.com", biens_citya, fiche_citya),
    "orpi": ("Orpi", "https://www.orpi.com", biens_orpi, fiche_orpi),
}


def collecter(cle, c):
    """Renvoie (retenus, compteur de rejets, nombre de biens lus, message d'erreur)."""
    nom, base, lister, lire_fiche = SITES[cle]
    retenus, rejets, vus, erreur = [], {}, set(), ""

    def rejeter(raison):
        rejets[raison] = rejets.get(raison, 0) + 1

    try:
        client = Client(base)
        candidats = []
        for b in lister(client, c):
            if b["url"] in vus:
                continue
            vus.add(b["url"])
            raison = motif_rejet(b, c)
            if raison:
                rejeter(raison)
            else:
                candidats.append(b)
        for b in candidats:
            page = client.lire(b["url"])
            if not page:
                rejeter("fiche indisponible")
                continue
            b.update({k: v for k, v in lire_fiche(page).items() if v not in (None, "")})
            raison = motif_rejet(b, c)
            if raison:
                rejeter(raison)
            else:
                retenus.append(finaliser(b, c, nom))
    except SiteRefuse as e:
        erreur = str(e)
    if not vus and not erreur:
        erreur = "aucun bien lu : la structure du site a peut-être changé"
    return retenus, rejets, len(vus), erreur


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Collecte Foncia, Citya et Orpi")
    ap.add_argument("--config", default=str(pathlib.Path(__file__).resolve().parent.parent / "config.md"))
    ap.add_argument("--sortie")
    args = ap.parse_args()
    if not pathlib.Path(args.config).exists():
        sys.exit(f"Configuration introuvable : {args.config}")
    conf = lire_config(args.config)
    c = lire_criteres(conf)
    sites = [s.strip().lower() for s in conf.get("COLLECTEUR_SITES", "").split(",") if s.strip()]
    inconnus = [s for s in sites if s not in SITES]
    if inconnus:
        sys.exit("COLLECTEUR_SITES inconnu : " + ", ".join(inconnus))
    sortie = pathlib.Path(args.sortie or pathlib.Path(
        conf.get("DOSSIER_RECHERCHE") or "~/loc-hunt-cote-azur") / "agences.json").expanduser()

    tout = []
    for s in sites:
        retenus, rejets, vus, erreur = collecter(s, c)
        tout += retenus
        detail = ", ".join(f"{k} {v}" for k, v in sorted(rejets.items())) or "aucun"
        print(f"[{SITES[s][0]}] lus : {vus} | retenus : {len(retenus)} | rejets : {detail}"
              + (f" | ATTENTION : {erreur}" if erreur else ""))
    sortie.parent.mkdir(parents=True, exist_ok=True)
    sortie.write_text(json.dumps(tout, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] {len(tout)} annonce(s) -> {sortie}")


if __name__ == "__main__":
    main()
