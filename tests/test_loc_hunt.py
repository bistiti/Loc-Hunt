"""Tests hors ligne : python3 -m unittest discover tests"""
import json
import pathlib
import sys
import unittest

RACINE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE / "scripts"))
import collecter_agences as ca  # noqa: E402
import garde_envoi as ge  # noqa: E402

C = ca.lire_criteres(ca.lire_config(RACINE / "config.example.md"))


def bien(**k):
    return {"titre": "T4", "url": "https://x/1", "type": "Appartement", "commune": "Beausoleil",
            "code_postal": "06240", "pieces": 4, "loyer": 1500, "cc": True, "dpe": "C", **k}


class Criteres(unittest.TestCase):
    def test_config(self):
        self.assertEqual((C["pieces"], C["loyer"], C["dpe"]), (4, 1600, set("ABCD")))
        self.assertEqual(len(C["prioritaires"]), 5)
        self.assertEqual(len(C["secondaires"]), 6)

    def test_rejets(self):
        r = lambda **k: ca.motif_rejet(bien(**k), C)
        self.assertIsNone(r())
        self.assertEqual(r(pieces=3), "pièces")
        self.assertEqual(r(dpe="E"), "DPE")
        self.assertEqual(r(loyer=1751), "loyer")
        self.assertIsNone(r(loyer=1750))
        self.assertEqual(r(commune="Drap"), "hors zone")
        self.assertEqual(r(commune="Nice", description="Quartier Ariane"), "zone à éviter")
        self.assertEqual(r(description="Location saisonnière"), "courte durée")
        self.assertIsNone(r(commune="Monaco", dpe="E"))
        self.assertIsNone(r(dpe="", pieces=None, loyer=None))

    def test_priorites(self):
        p = lambda **k: ca.finaliser(bien(**k), C, "X")
        self.assertEqual(p()["priorite"], "High")
        self.assertEqual(p(commune="Nice")["priorite"], "Medium")
        self.assertEqual(p(loyer=1700)["priorite"], "Low")
        sans = p(dpe="")
        self.assertEqual((sans["priorite"], sans["notes"]), ("Medium", "DPE à vérifier"))


class Pages(unittest.TestCase):
    def test_citya(self):
        page = '<script type="application/ld+json">' + json.dumps({"itemListElement": [
            {"price": 99, "url": "p", "itemOffered": {"@type": "ParkingFacility"}},
            {"price": 1450, "url": "u", "itemOffered": {
                "@type": "Apartment", "name": "Location appartement de 4 pièces de 81.5m² à Nice",
                "address": {"addressLocality": "Nice", "postalCode": "06100"}}}]}) + "</script>"
        (b,) = ca.liste_citya(page)
        self.assertEqual((b["pieces"], b["surface"], b["loyer"]), (4, 81.5, 1450))

    def test_foncia(self):
        page = ('<app-annonce-card><img alt="x"><p class="foncia-card-price"><span>1 480,50&nbsp;€</span>'
                '<sup>/ mois CC</sup></p><p class="foncia-card-place">Nice (06100)</p>'
                '<a class="foncia-card-title-big" href="/location/nice-06/appartement/12.htm">'
                'Location Appartement 4 pièces 80.2 m² - Nice 06100</a><span class="dpe-class dpe-class-D">')
        (b,) = ca.liste_foncia(page)
        self.assertEqual((b["loyer"], b["pieces"], b["surface"], b["dpe"], b["cc"]), (1480.5, 4, 80.2, "D", True))

    def test_orpi(self):
        (b,) = ca.liste_orpi("<loc>https://www.orpi.com/annonce-location-appartement-t4-roquebrune-cap-martin-06190-ab/</loc>")
        self.assertEqual((b["pieces"], ca.norm(b["commune"])), (4, "roquebrunecapmartin"))
        f = ca.fiche_orpi('<title>Location appartement 95,60 m² T4 à Nice (06300), 2 035 € | Orpi</title>'
                          '<b>/mois</b> <i>Charges comprises</i><ul class="c-dpe "><li class="c-dpe__index--4\n'
                          ' c-dpe__index--active">\n D </li></ul><ul class="c-dpe c-dpe--ges">'
                          '<li class="c-dpe__index--active">B</li></ul>')
        self.assertEqual((f["loyer"], f["surface"], f["dpe"], f["cc"]), (2035, 95.6, "D", True))

    def test_robots(self):
        r = ca.regles_robots("User-agent: *\nDisallow : /*?\nDisallow: /api*\nAllow: /*?ok\n\nUser-agent: X\nDisallow: /")
        self.assertTrue(ca.autorise(r, "https://a/location/nice"))
        self.assertFalse(ca.autorise(r, "https://a/location?p=1"))
        self.assertTrue(ca.autorise(r, "https://a/location?ok"))
        self.assertFalse(ca.autorise(r, "https://a/api/x"))


class Envoi(unittest.TestCase):
    def test_destinataire(self):
        v = lambda **k: ge.verifier({"tool_input": k}, "RECAP_DESTINATAIRE=moi@example.com   # x\n")
        self.assertIsNone(v(to=["moi@example.com"]))
        self.assertTrue(v(to=["autre@example.com"]))
        self.assertTrue(v(to=["moi@example.com", "autre@example.com"]))
        self.assertTrue(v(to=["moi@example.com"], bcc=["autre@example.com"]))
        self.assertTrue(v(draftId="1"))
        self.assertTrue(ge.verifier({"tool_input": {"to": ["a@b.c"]}}, ""))


if __name__ == "__main__":
    unittest.main()
