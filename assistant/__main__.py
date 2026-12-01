"""Poser des questions à l'assistant en ligne de commande.

    uv run python -m assistant "Prix médian au m² des appartements à Sète en 2025 ?"
    uv run python -m assistant            # conversation, ligne vide pour quitter

Chaque réponse est suivie de la requête DAX équivalente, à coller dans la vue Requête DAX de Power BI Desktop
pour vérifier les chiffres sur le modèle lui-même.
"""

from __future__ import annotations

import sys

from assistant import agent
from assistant.moteur import Moteur


def affiche(reponse: agent.Reponse) -> None:
    print(f"\n{reponse.texte}\n")
    for appel in reponse.appels:
        if appel.erreur:
            print(f"  [requête refusée par le moteur] {appel.erreur}")
        else:
            print("  Requête DAX équivalente :")
            print("    " + appel.resultat["dax"].replace("\n", "\n    "))
    print(f"\n  {reponse.modele} · {reponse.latence_ms / 1000:.1f} s · {reponse.cout_usd:.4f} $\n")


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    moteur = Moteur()
    if len(sys.argv) > 1:
        affiche(agent.repondre(" ".join(sys.argv[1:]), moteur))
        return
    historique: list = []
    while question := input("Question > ").strip():
        reponse = agent.repondre(question, moteur, historique=historique)
        historique = reponse.historique
        affiche(reponse)


if __name__ == "__main__":
    main()
