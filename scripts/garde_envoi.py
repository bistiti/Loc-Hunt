#!/usr/bin/env python3
"""Hook PreToolUse : n'autorise l'envoi Gmail que vers RECAP_DESTINATAIRE (config.md).

La routine lit des emails écrits par des tiers et tourne sans surveillance. Ce contrôle
empêche qu'un texte piégé dans une annonce fasse partir un message vers une autre adresse.
Code de sortie 2 = envoi bloqué.
"""

import json
import pathlib
import re
import sys


def verifier(appel, config):
    m = re.search(r"^RECAP_DESTINATAIRE=([^\s#]+)", config, re.M)
    if not m:
        return "RECAP_DESTINATAIRE absent de config.md"
    args = appel.get("tool_input") or {}
    if args.get("draftId"):
        return "envoi d'un brouillon existant interdit"
    if args.get("cc") or args.get("bcc"):
        return "Cc et Cci interdits"
    if args.get("attachments"):
        return "pièces jointes interdites"
    a = args.get("to") or []
    a = [a] if isinstance(a, str) else a
    if [str(x).strip().lower() for x in a] != [m.group(1).lower()]:
        return "destinataire différent de RECAP_DESTINATAIRE"
    return None


def main():
    try:
        appel = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        config = (pathlib.Path(__file__).resolve().parent.parent / "config.md").read_text(encoding="utf-8")
        refus = verifier(appel, config)
    except Exception as e:  # au moindre doute, on bloque
        refus = f"contrôle impossible ({type(e).__name__})"
    if refus:
        print(f"Envoi bloque : {refus}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
