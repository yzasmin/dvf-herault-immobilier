"""Évaluation de l'assistant sur `questions.json`.

Les valeurs attendues ne viennent pas du moteur évalué : elles sont relevées dans les sorties du moteur de
Power BI Desktop (`results/powerbi/`) et dans les indicateurs du pipeline SQL (`results/ind_*.csv`).

Usage :
    uv run python -m assistant.evaluation --mode api          # appelle Claude et enregistre les réponses
    uv run python -m assistant.evaluation --mode enregistre   # rejoue les réponses, sans clé ni réseau
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys

from assistant import agent
from assistant.catalogue import RACINE
from assistant.moteur import Moteur

QUESTIONS = RACINE / "assistant" / "questions.json"
_NOMBRE = re.compile(r"\d{1,3}(?:[   ]\d{3})+(?:,\d+)?|\d+(?:,\d+)?")


def nombres(texte: str) -> set[str]:
    """Nombres d'un texte, espaces de milliers retirés : « 3 425 € » et « 3425 € » donnent « 3425 »."""
    return {re.sub(r"[   ]", "", n) for n in _NOMBRE.findall(texte)}


def note(attendu: dict, reponse: agent.Reponse) -> tuple[bool, list[str]]:
    """Renvoie (correct, motifs d'échec)."""
    if attendu.get("refus"):
        return (True, []) if reponse.refus else (False, ["refus attendu, réponse chiffrée donnée"])
    if reponse.refus:
        return False, ["refus alors que la question est couverte"]
    trouves = nombres(reponse.texte)
    texte = reponse.texte.lower()
    echecs = [f"valeur absente : {v}" for v in attendu.get("nombres", []) if not nombres(v) <= trouves]
    echecs += [f"texte absent : {t}" for t in attendu.get("textes", []) if t.lower() not in texte]
    return not echecs, echecs


def evalue(mode: str) -> dict:
    moteur = Moteur()
    dossier = agent.DOSSIER_REPONSES / agent.MODELE
    lignes = []
    for q in json.loads(QUESTIONS.read_text(encoding="utf-8")):
        reponse = agent.repondre(q["question"], moteur, mode=mode, enregistrement=dossier / f"{q['id']}.json")
        correct, echecs = note(q["attendu"], reponse)
        lignes.append({
            "id": q["id"],
            "question": q["question"],
            "refus_attendu": bool(q["attendu"].get("refus")),
            "correct": correct,
            "echecs": echecs,
            "texte": reponse.texte,
            "requetes": [{"entree": a.entree, "erreur": a.erreur,
                          "dax": a.resultat["dax"] if a.resultat else None} for a in reponse.appels],
            "modele_ayant_repondu": reponse.modele,
            "jetons": reponse.jetons,
            "cout_usd": round(reponse.cout_usd, 6),
            "latence_ms": reponse.latence_ms,
        })
        print(f"{'OK ' if correct else 'KO '} {q['id']} {reponse.latence_ms / 1000:5.1f} s  {'; '.join(echecs)}")

    couvertes = [ligne for ligne in lignes if not ligne["refus_attendu"]]
    hors = [ligne for ligne in lignes if ligne["refus_attendu"]]
    resume = {
        "modele": agent.MODELE,
        "effort": agent.EFFORT,
        "questions": len(lignes),
        "exactes": f"{sum(ligne['correct'] for ligne in couvertes)}/{len(couvertes)}",
        "refus_corrects": f"{sum(ligne['correct'] for ligne in hors)}/{len(hors)}",
        "appels_outil_par_question": round(statistics.mean(len(ligne["requetes"]) for ligne in lignes), 2),
        "latence_mediane_s": round(statistics.median(ligne["latence_ms"] for ligne in lignes) / 1000, 1),
        "cout_total_usd": round(sum(ligne["cout_usd"] for ligne in lignes), 4),
        "cout_moyen_usd": round(statistics.mean(ligne["cout_usd"] for ligne in lignes), 5),
    }
    sortie = RACINE / "results" / "assistant" / f"evaluation_{agent.MODELE}.json"
    sortie.parent.mkdir(parents=True, exist_ok=True)
    sortie.write_text(json.dumps({"resume": resume, "questions": lignes}, ensure_ascii=False, indent=1) + "\n",
                      encoding="utf-8")
    return resume


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parseur = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parseur.add_argument("--mode", choices=["api", "enregistre"], default="enregistre")
    print(json.dumps(evalue(parseur.parse_args().mode), ensure_ascii=False, indent=1))
