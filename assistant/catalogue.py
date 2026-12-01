"""Lecture du catalogue du modèle sémantique dans les fichiers TMDL.

Le catalogue est la seule source des noms de mesures proposés à Claude : si une mesure est ajoutée ou renommée
dans Power BI, l'assistant la voit au prochain lancement, sans liste recopiée dans le code.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

RACINE = Path(__file__).resolve().parents[1]
DOSSIER_TMDL = RACINE / "powerbi" / "DVF-Herault.SemanticModel" / "definition" / "tables"

_DEBUT_MESURE = re.compile(r"^\tmeasure (?:'((?:[^']|'')+)'|(\S+)) =\s*(.*)$")


@dataclass(frozen=True)
class Mesure:
    nom: str
    expression: str
    format: str
    dossier: str


def lire_mesures(chemin: Path = DOSSIER_TMDL / "Mesures.tmdl") -> list[Mesure]:
    """Renvoie les mesures dans l'ordre du fichier, avec leur expression DAX, leur format et leur dossier."""
    mesures: list[Mesure] = []
    courant: dict | None = None
    for ligne in chemin.read_text(encoding="utf-8").splitlines():
        debut = _DEBUT_MESURE.match(ligne)
        if debut:
            if courant:
                mesures.append(_fige(courant))
            nom = (debut.group(1) or debut.group(2)).replace("''", "'")
            courant = {"nom": nom, "expression": [debut.group(3)] if debut.group(3) else [], "proprietes": False}
            continue
        if courant is None:
            continue
        if ligne.startswith(("\tcolumn ", "\tpartition ")):
            mesures.append(_fige(courant))
            courant = None
            continue
        propriete = re.match(r"^\t\t(lineageTag|formatString|displayFolder): (.*)$", ligne)
        if propriete:
            courant["proprietes"] = True
            courant[propriete.group(1)] = propriete.group(2).strip()
        elif not courant["proprietes"] and ligne.strip():
            courant["expression"].append(ligne.strip())
    if courant:
        mesures.append(_fige(courant))
    return mesures


def _fige(courant: dict) -> Mesure:
    return Mesure(
        nom=courant["nom"],
        expression=" ".join(courant["expression"]),
        format=courant.get("formatString", ""),
        dossier=courant.get("displayFolder", ""),
    )
