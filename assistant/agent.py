"""Boucle de dialogue avec Claude : la question, les appels à l'outil `interroger_modele`, la réponse rédigée.

Deux modes, comme l'agent d'extraction du dépôt courtage-erp :
- `api` appelle Claude et enregistre chaque réponse dans `results/assistant/reponses/<modèle>/` ;
- `enregistre` rejoue ces réponses sans clé ni réseau, et refuse une réponse dont la requête a changé depuis
  l'enregistrement (instructions, catalogue de mesures, résultat du moteur ou modèle différents).
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from assistant.catalogue import RACINE
from assistant.moteur import AXES, Moteur, RequeteInvalide

MODELE = os.environ.get("ASSISTANT_MODELE", "claude-opus-5-5")
EFFORT = os.environ.get("ASSISTANT_EFFORT", "medium")
MAX_APPELS = 6
DOSSIER_REPONSES = RACINE / "results" / "assistant" / "reponses"
# Prix en dollars par million de jetons (entrée, sortie), tarif public de l'API au 01/12/2026
PRIX = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}
# Modèles qui acceptent le repli côté serveur quand le premier modèle décline une demande
AVEC_REPLI = {"claude-opus-5-5", "claude-sonnet-5-5"}
MARQUEUR_REFUS = "Je ne peux pas répondre"

SYSTEME = f"""Tu es l'assistant du tableau de bord « Marché immobilier de l'Hérault ». Tu réponds en français \
aux questions sur les ventes de logements (maisons et appartements) enregistrées dans les Demandes de valeurs \
foncières (DVF) pour les communes de l'Hérault, de 2021 à 2025.

Règles :
1. Tout chiffre de ta réponse vient d'un appel à l'outil interroger_modele. Tu ne calcules rien toi-même, tu \
n'estimes rien et tu ne réponds jamais de mémoire. Recopie chaque valeur telle qu'elle figure dans le champ \
« affichage » (« 3 425 € », « 3,8 % », « 19 601 »), sans l'arrondir ni la convertir : pas de « 3,4 k€ », pas \
de « 5,4 milliards ».
2. Si la question sort de ce que mesure le modèle (loyers, logement social, autres départements, terrains, \
locaux professionnels, prévisions, détail d'une vente ou d'une personne, ou tout autre sujet), commence ta \
réponse par « {MARQUEUR_REFUS} », puis dis en une phrase ce que couvre le modèle. Fais de même quand l'outil \
signale qu'une commune, une année ou un type de bien n'existe pas dans le modèle.
3. Pour comparer ou classer des communes, utilise « Prix m² médian publiable » : la médiane n'est publiée \
qu'à partir de 30 ventes.
4. Quand la question ne précise pas l'année, le type de bien ou la commune, ne filtre pas sur ce critère et \
dis-le (par exemple « toutes années confondues, de 2021 à 2025 »).
5. Réponds en trois phrases au plus, en rappelant le périmètre des chiffres cités (commune, type de bien, \
année). Pas de titre ni de tableau, sauf si on te le demande."""


def outil(moteur: Moteur) -> dict:
    """Définition de l'outil, construite à partir du catalogue TMDL : l'assistant ne peut nommer que ces mesures."""
    lignes = [
        f"- {m.nom} (dossier {m.dossier}, format {m.format}) = {m.expression}" for m in moteur.mesures.values()
    ]
    description = (
        "Interroge le modèle sémantique Power BI « DVF Hérault » (ventes de logements de 2021 à 2025) et renvoie "
        "les valeurs des mesures demandées, par ligne d'axe, dans le contexte de filtre indiqué. Les mesures "
        "N-1 et Évolution comparent la dernière année filtrée à l'année précédente ; sans filtre d'année, "
        f"la dernière année du modèle ({moteur.annees[-1]}). Mesures disponibles, avec leur formule DAX :\n"
        + "\n".join(lignes)
    )
    noms = list(moteur.mesures)
    liste = {"type": "array", "items": {"type": "string"}}
    entiers = {"type": "array", "items": {"type": "integer"}}
    return {
        "name": "interroger_modele",
        "description": description,
        "strict": True,
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["mesures", "axes", "filtres", "tri", "limite"],
            "properties": {
                "mesures": {"type": "array", "items": {"type": "string", "enum": noms},
                            "description": "Une ou plusieurs mesures du modèle."},
                "axes": {"type": "array", "items": {"type": "string", "enum": list(AXES)},
                         "description": "Colonnes de regroupement (une ligne par valeur). Vide : une seule ligne."},
                "filtres": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["annees", "mois", "communes", "types_bien"],
                    "properties": {
                        "annees": {**entiers, "description": f"De {moteur.annees[0]} à {moteur.annees[-1]}."},
                        "mois": {**entiers, "description": "Numéros de mois, 1 à 12."},
                        "communes": {**liste, "description": "Noms de communes de l'Hérault."},
                        "types_bien": {"type": "array", "items": {"type": "string", "enum": moteur.types_bien}},
                    },
                },
                "tri": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["mesure", "ordre"],
                    "properties": {
                        "mesure": {"type": "string", "enum": ["", *noms], "description": "Vide : pas de tri."},
                        "ordre": {"type": "string", "enum": ["desc", "asc"]},
                    },
                },
                "limite": {"type": "integer", "description": "Nombre de lignes à garder après le tri, 0 pour toutes."},
            },
        },
    }


@dataclass
class Appel:
    entree: dict
    resultat: dict | None = None
    erreur: str | None = None


@dataclass
class Reponse:
    question: str
    texte: str = ""
    appels: list[Appel] = field(default_factory=list)
    jetons: dict = field(default_factory=lambda: {"entree": 0, "sortie": 0, "cache_lu": 0, "cache_ecrit": 0})
    latence_ms: int = 0
    modele: str = MODELE
    arret: str = ""
    historique: list = field(default_factory=list)

    @property
    def refus(self) -> bool:
        return MARQUEUR_REFUS.lower() in self.texte.replace("’", "'").lower()

    @property
    def cout_usd(self) -> float:
        prix_entree, prix_sortie = PRIX.get(self.modele, (0.0, 0.0))
        j = self.jetons
        cout = (j["entree"] + 1.25 * j["cache_ecrit"] + 0.1 * j["cache_lu"]) * prix_entree + j["sortie"] * prix_sortie
        return cout / 1_000_000


def _empreinte(requete: dict) -> str:
    contenu = json.dumps(requete, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(contenu.encode("utf-8")).hexdigest()


def _appel_api(requete: dict) -> tuple[dict, int]:
    import anthropic

    espace = os.environ.get("ANTHROPIC_WORKSPACE_ID")
    client = anthropic.Anthropic(default_headers={"anthropic-workspace-id": espace} if espace else None)
    debut = time.perf_counter()
    if requete["model"] in AVEC_REPLI:
        reponse = client.beta.messages.create(
            **requete, betas=["server-side-fallback-2026-07-01"], fallbacks="default"
        )
    else:
        reponse = client.messages.create(**requete)
    return reponse.to_dict(), round((time.perf_counter() - debut) * 1000)


def _execute(moteur: Moteur, entree: dict) -> tuple[Appel, dict]:
    appel = Appel(entree=entree)
    try:
        resultat = moteur.executer(entree)
    except RequeteInvalide as erreur:
        appel.erreur = str(erreur)
        return appel, {"is_error": True, "content": str(erreur)}
    appel.resultat = resultat
    pour_claude = {
        "nb_lignes": resultat["nb_lignes"],
        "lignes": [
            {k: (v["affichage"] if isinstance(v, dict) else v) for k, v in ligne.items()} for ligne in resultat["lignes"]
        ],
        "lignes_tronquees": resultat["lignes_tronquees"],
        "filtres_appliques": resultat["requete"]["filtres"],
    }
    return appel, {"content": json.dumps(pour_claude, ensure_ascii=False)}


def repondre(question: str, moteur: Moteur, mode: str = "api", enregistrement: Path | None = None,
             historique: list | None = None) -> Reponse:
    """Répond à une question. `historique` permet de poursuivre une conversation (interface en ligne de commande)."""
    if mode not in ("api", "enregistre"):
        raise ValueError(f"mode inconnu : {mode}")
    messages = list(historique or []) + [{"role": "user", "content": question}]
    sortie = Reponse(question=question)
    enregistres = json.loads(enregistrement.read_text(encoding="utf-8"))["appels"] if mode == "enregistre" else []
    nouveaux = []

    for numero in range(MAX_APPELS):
        requete = {
            "model": MODELE,
            "max_tokens": 16000,
            "system": SYSTEME,
            "tools": [outil(moteur)],
            "messages": messages,
            "output_config": {"effort": EFFORT},
            "cache_control": {"type": "ephemeral"},
        }
        empreinte = _empreinte(requete)
        if mode == "api":
            reponse, latence = _appel_api(requete)
            nouveaux.append({"empreinte": empreinte, "latence_ms": latence, "reponse": reponse})
        else:
            if numero >= len(enregistres) or enregistres[numero]["empreinte"] != empreinte:
                raise RuntimeError(
                    f"réponse enregistrée périmée ou absente pour « {question} » (appel {numero + 1}) : "
                    "les instructions, le catalogue, le moteur ou le modèle ont changé, relancer en mode api"
                )
            reponse, latence = enregistres[numero]["reponse"], enregistres[numero]["latence_ms"]

        sortie.latence_ms += latence
        sortie.modele = reponse.get("model", MODELE)
        sortie.arret = reponse.get("stop_reason") or ""
        usage = reponse.get("usage") or {}
        sortie.jetons["entree"] += usage.get("input_tokens") or 0
        sortie.jetons["sortie"] += usage.get("output_tokens") or 0
        sortie.jetons["cache_lu"] += usage.get("cache_read_input_tokens") or 0
        sortie.jetons["cache_ecrit"] += usage.get("cache_creation_input_tokens") or 0

        contenu = reponse["content"]
        messages.append({"role": "assistant", "content": contenu})
        if sortie.arret == "refusal":
            sortie.texte = f"{MARQUEUR_REFUS} : la demande a été déclinée par le modèle."
            break
        demandes = [bloc for bloc in contenu if bloc.get("type") == "tool_use"]
        if sortie.arret != "tool_use" or not demandes:
            sortie.texte = "\n".join(b["text"] for b in contenu if b.get("type") == "text").strip()
            break
        resultats = []
        for bloc in demandes:
            appel, resultat = _execute(moteur, bloc["input"])
            sortie.appels.append(appel)
            resultats.append({"type": "tool_result", "tool_use_id": bloc["id"], **resultat})
        messages.append({"role": "user", "content": resultats})
    else:
        sortie.texte = f"{MARQUEUR_REFUS} : trop d'appels à l'outil sans réponse finale."

    if mode == "api" and enregistrement is not None:
        enregistrement.parent.mkdir(parents=True, exist_ok=True)
        enregistrement.write_text(
            json.dumps({"modele": MODELE, "effort": EFFORT, "question": question, "appels": nouveaux},
                       ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8",
        )
    sortie.historique = messages
    return sortie
