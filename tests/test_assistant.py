"""Tests de l'assistant : catalogue TMDL, concordance du moteur avec Power BI, garde-fous, notation, rejeu."""

from __future__ import annotations

import json
import math

import pandas as pd
import pytest

from assistant import agent
from assistant.catalogue import RACINE, lire_mesures
from assistant.evaluation import QUESTIONS, nombres, note
from assistant.moteur import DOSSIER_DONNEES, Moteur, RequeteInvalide, formate

DONNEES = (DOSSIER_DONNEES / "fait_ventes.parquet").exists()
besoin_donnees = pytest.mark.skipif(not DONNEES, reason="tables du modèle absentes : lancer scripts/pipeline.py")

# Alias des colonnes des requêtes de contrôle (powerbi/controles/*.dax) -> mesure du modèle
ALIAS = {
    "Nb ventes": "Nb ventes", "Nb ventes N-1": "Nb ventes N-1", "Evolution volume": "Évolution volume %",
    "Prix m2 median": "Prix m² médian", "Prix m2 moyen": "Prix m² moyen",
    "Prix m2 1er quartile": "Prix m² 1er quartile", "Prix m2 3e quartile": "Prix m² 3e quartile",
    "Prix m2 median N-1": "Prix m² médian N-1", "Evolution prix": "Évolution prix m² %",
    "Prix m2 median 2021": "Prix m² médian 2021", "Evolution depuis 2021": "Évolution depuis 2021 %",
    "Valeur mediane": "Valeur médiane", "Surface mediane": "Surface médiane", "Volume d affaires": "Volume d'affaires",
    "Part des maisons": "Part des maisons %", "Seuil de publication": "Seuil de publication",
    "Prix m2 median publiable": "Prix m² médian publiable", "Prix m2 median Herault": "Prix m² médian Hérault",
    "Ecart a l Herault": "Écart à l'Hérault %", "Rang prix commune": "Rang prix commune",
}
AXES_CSV = {"dim_date[annee]": "annee", "dim_type_bien[type_bien]": "type_bien", "dim_commune[nom_commune]": "commune"}
CONTROLES = {
    "01_total": {},
    "02_par_annee": {},
    "03_par_annee_type": {},
    "04_villes_2025": {"annees": [2025], "communes": ["Montpellier", "Sète", "Béziers"]},
}


@pytest.fixture(scope="module")
def moteur() -> Moteur:
    return Moteur()


def test_catalogue_lit_les_20_mesures_du_tmdl():
    mesures = {m.nom: m for m in lire_mesures()}
    assert len(mesures) == 20
    assert mesures["Volume d'affaires"].expression == "SUM ( fait_ventes[valeur_fonciere] )"
    assert mesures["Évolution prix m² %"].format == "0.0 %"
    assert "RANKX" in mesures["Rang prix commune"].expression


@besoin_donnees
def test_toutes_les_mesures_du_modele_sont_prises_en_charge(moteur):
    assert moteur.mesures_non_prises_en_charge == []
    schema = agent.outil(moteur)["input_schema"]["properties"]["mesures"]["items"]["enum"]
    assert schema == [m.nom for m in lire_mesures()]


@besoin_donnees
@pytest.mark.parametrize("controle", CONTROLES)
def test_le_moteur_reproduit_les_valeurs_de_power_bi(moteur, controle):
    """Chaque cellule renvoyée par Power BI Desktop pour les requêtes de contrôle est recalculée par le moteur."""
    pbi = pd.read_csv(RACINE / "results" / "powerbi" / f"{controle}.csv", decimal=",", encoding="utf-8-sig", dtype=str)
    axes = [AXES_CSV[c] for c in pbi.columns if c in AXES_CSV]
    mesures = [ALIAS[c.strip("[]")] for c in pbi.columns if c not in AXES_CSV]
    resultat = moteur.executer({"mesures": mesures, "axes": axes, "filtres": CONTROLES[controle]})
    assert resultat["nb_lignes"] == len(pbi)
    index = {tuple(str(ligne[a]) for a in axes): ligne for ligne in resultat["lignes"]}
    comparees = 0
    for _, attendu in pbi.iterrows():
        ligne = index[tuple(str(attendu[c]) for c in pbi.columns if c in AXES_CSV)]
        for colonne in pbi.columns:
            if colonne in AXES_CSV:
                continue
            obtenu = ligne[ALIAS[colonne.strip("[]")]]["valeur"]
            brut = attendu[colonne]
            if pd.isna(brut) or brut == "":
                assert obtenu is None, (colonne, attendu.to_dict())
            else:
                assert math.isclose(obtenu, float(brut.replace(",", ".")), rel_tol=1e-9), (colonne, attendu.to_dict())
            comparees += 1
    assert comparees >= 10


@besoin_donnees
def test_dax_genere_pour_un_classement(moteur):
    dax = moteur.executer({
        "mesures": ["Prix m² médian publiable"], "axes": ["commune"],
        "filtres": {"annees": [2025], "types_bien": ["Appartement"]},
        "tri": {"mesure": "Prix m² médian publiable", "ordre": "desc"}, "limite": 3,
    })["dax"]
    assert dax.startswith("EVALUATE\nTOPN (\n    3,")
    assert 'TREATAS ( { "Appartement" }, dim_type_bien[type_bien] )' in dax
    assert "ORDER BY [Prix m² médian publiable] DESC" in dax


@besoin_donnees
def test_garde_fous_du_moteur(moteur):
    assert moteur.resoudre_commune("st jean de vedas") == "Saint-Jean-de-Védas"
    assert moteur.resoudre_commune("SETE") == "Sète"
    with pytest.raises(RequeteInvalide, match="Lyon"):
        moteur.executer({"mesures": ["Nb ventes"], "filtres": {"communes": ["Lyon"]}})
    with pytest.raises(RequeteInvalide, match="aucune prévision"):
        moteur.executer({"mesures": ["Nb ventes"], "filtres": {"annees": [2027]}})
    with pytest.raises(RequeteInvalide, match="absentes du modèle"):
        moteur.executer({"mesures": ["Loyer moyen"]})
    with pytest.raises(RequeteInvalide, match="Types de bien"):
        moteur.executer({"mesures": ["Nb ventes"], "filtres": {"types_bien": ["Terrain"]}})


def test_formats_power_bi():
    assert formate(4193.5, "#,0 €") == "4 194 €"  # demi arrondi vers le haut, comme Power BI
    assert formate(2364.5044, "#,0 €") == "2 365 €"
    assert formate(0.037735849, "0.0 %") == "3,8 %"
    assert formate(-0.473684, "0.0 %") == "-47,4 %"
    assert formate(105463, "#,0") == "105 463"
    assert formate(None, "#,0") == "(vide)"


def test_notation():
    assert nombres("Le prix est de 3 425 € (+3,8 %), soit 3425 €.") == {"3425", "3,8"}
    ok = agent.Reponse(question="", texte="En 2025, 3 425 € pour les appartements de Montpellier.")
    assert note({"nombres": ["3 425 €"]}, ok) == (True, [])
    assert note({"nombres": ["3 424 €"]}, ok)[0] is False
    refus = agent.Reponse(question="", texte="Je ne peux pas répondre : le modèle ne couvre pas les loyers.")
    assert note({"refus": True}, refus) == (True, [])
    assert note({"nombres": ["3 425 €"]}, refus)[0] is False


def test_jeu_de_questions_bien_forme():
    questions = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    assert len({q["id"] for q in questions}) == len(questions)
    assert all(q["source"] and q["attendu"] for q in questions)


ENREGISTREES = agent.DOSSIER_REPONSES / agent.MODELE


@besoin_donnees
@pytest.mark.skipif(not ENREGISTREES.exists(), reason="aucune réponse enregistrée pour ce modèle")
def test_les_reponses_enregistrees_se_rejouent(moteur):
    """Rejoue l'évaluation sans réseau : échoue si une requête a changé depuis l'enregistrement."""
    for q in json.loads(QUESTIONS.read_text(encoding="utf-8")):
        reponse = agent.repondre(q["question"], moteur, mode="enregistre", enregistrement=ENREGISTREES / f"{q['id']}.json")
        assert reponse.texte
