"""Exécution d'une requête sémantique : mesures du modèle, axes d'analyse et filtres choisis par l'assistant.

Le moteur reproduit la sémantique des mesures DAX de `Mesures.tmdl` sur les tables du modèle chargées dans
DuckDB : contexte de filtre, REMOVEFILTERS des mesures N-1, CALCULATE sur le type de bien, RANKX dense, BLANK
quand un dénominateur manque. Les tests comparent ses résultats aux valeurs renvoyées par le moteur de
Power BI Desktop (`results/powerbi/*.csv`).

Rien de ce que propose le modèle de langage n'est exécuté tel quel : la requête est un objet validé dont
chaque champ appartient à une liste fermée, et le SQL est construit ici, avec des paramètres liés.
"""

from __future__ import annotations

import difflib
import unicodedata
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import duckdb

from assistant.catalogue import RACINE, Mesure, lire_mesures

DOSSIER_DONNEES = RACINE / "data" / "processed" / "powerbi"
MAX_LIGNES_RENVOYEES = 40

# Axe exposé à l'assistant -> (colonne DAX, colonne de la vue DuckDB)
AXES = {
    "annee": ("dim_date[annee]", "annee"),
    "mois": ("dim_date[mois]", "mois"),
    "commune": ("dim_commune[nom_commune]", "nom_commune"),
    "type_bien": ("dim_type_bien[type_bien]", "type_bien"),
}
COLONNES_DATE = {"annee", "mois"}

AGREGATS = {
    "nb": "COUNT(*)",
    "somme_valeur": "SUM(valeur_fonciere)",
    "med_prix": "MEDIAN(prix_m2)",
    "moy_prix": "AVG(prix_m2)",
    "q1_prix": "QUANTILE_CONT(prix_m2, 0.25)",
    "q3_prix": "QUANTILE_CONT(prix_m2, 0.75)",
    "med_valeur": "MEDIAN(valeur_fonciere)",
    "med_surface": "MEDIAN(surface_bati)",
}
# Mesures qui ne sont qu'un agrégat dans le contexte courant
MESURES_SIMPLES = {
    "Nb ventes": "nb",
    "Volume d'affaires": "somme_valeur",
    "Prix m² médian": "med_prix",
    "Prix m² moyen": "moy_prix",
    "Prix m² 1er quartile": "q1_prix",
    "Prix m² 3e quartile": "q3_prix",
    "Valeur médiane": "med_valeur",
    "Surface médiane": "med_surface",
}
MESURES_CALCULEES = {
    "Nb ventes N-1",
    "Évolution volume %",
    "Part des maisons %",
    "Prix m² médian N-1",
    "Évolution prix m² %",
    "Prix m² médian 2021",
    "Évolution depuis 2021 %",
    "Seuil de publication",
    "Prix m² médian publiable",
    "Prix m² médian Hérault",
    "Écart à l'Hérault %",
    "Rang prix commune",
}

Contexte = tuple[tuple[str, tuple], ...]


class RequeteInvalide(ValueError):
    """La requête ne peut pas être évaluée ; le message est renvoyé tel quel à l'assistant."""


def _normalise(texte: str) -> str:
    sans_accent = unicodedata.normalize("NFKD", texte).encode("ascii", "ignore").decode()
    mots = sans_accent.lower().replace("-", " ").replace("'", " ").split()
    return " ".join("saint" if m == "st" else "sainte" if m == "ste" else m for m in mots)


# --- Contexte de filtre --------------------------------------------------------------------------------------


def _ctx(filtres: dict[str, tuple]) -> Contexte:
    return tuple(sorted((col, tuple(sorted(vals))) for col, vals in filtres.items() if vals))


def _avec(ctx: Contexte, col: str, valeurs: tuple) -> Contexte:
    filtres = dict(ctx)
    filtres[col] = valeurs
    return _ctx(filtres)


def _sans(ctx: Contexte, colonnes: set[str]) -> Contexte:
    return tuple((c, v) for c, v in ctx if c not in colonnes)


# --- Arithmétique DAX : BLANK vaut 0 dans une soustraction, DIVIDE renvoie BLANK ----------------------------


def _moins(a, b):
    if a is None and b is None:
        return None
    return (a or 0) - (b or 0)


def _divise(num, den):
    if num is None or not den:
        return None
    return num / den


class Moteur:
    def __init__(self, dossier: Path = DOSSIER_DONNEES):
        if not (dossier / "fait_ventes.parquet").exists():
            raise FileNotFoundError(
                f"{dossier / 'fait_ventes.parquet'} absent : lancer scripts/telecharger.py puis scripts/pipeline.py"
            )
        self.con = duckdb.connect()
        # Chemins insérés dans le SQL : l'apostrophe (« Offre d'emploi ») doit être doublée.
        p = {
            n: (dossier / f"{n}.parquet").as_posix().replace("'", "''")
            for n in ("fait_ventes", "dim_date", "dim_commune", "dim_type_bien")
        }
        self.con.execute(
            f"""
            CREATE TABLE v AS
            SELECT d.annee, d.mois, c.nom_commune, t.type_bien, f.valeur_fonciere, f.surface_bati, f.prix_m2
            FROM read_parquet('{p['fait_ventes']}') f
            JOIN read_parquet('{p['dim_date']}') d ON d.date = f.date
            JOIN read_parquet('{p['dim_commune']}') c ON c.code_commune = f.code_commune
            JOIN read_parquet('{p['dim_type_bien']}') t ON t.code_type_bien = f.code_type_bien
            """
        )

        def colonne(sql: str) -> list:
            return [r[0] for r in self.con.execute(sql).fetchall()]

        self.annees = colonne(f"SELECT DISTINCT annee FROM read_parquet('{p['dim_date']}') ORDER BY 1")
        self.communes = colonne(f"SELECT nom_commune FROM read_parquet('{p['dim_commune']}') ORDER BY 1")
        self.types_bien = colonne(f"SELECT type_bien FROM read_parquet('{p['dim_type_bien']}') ORDER BY 1")
        self._index_communes = {_normalise(n): n for n in self.communes}

        catalogue = lire_mesures()
        implementees = set(MESURES_SIMPLES) | MESURES_CALCULEES
        self.mesures: dict[str, Mesure] = {m.nom: m for m in catalogue if m.nom in implementees}
        self.mesures_non_prises_en_charge = [m.nom for m in catalogue if m.nom not in implementees]
        seuil = self.mesures.get("Seuil de publication")
        self.seuil = int(seuil.expression) if seuil and seuil.expression.isdigit() else 30
        self._memo: dict[tuple[str, Contexte], float | None] = {}
        self._rangs: dict[Contexte, list[float]] = {}

    # --- Agrégats ---------------------------------------------------------------------------------------------

    def _where(self, ctx: Contexte) -> tuple[str, list]:
        clauses, params = [], []
        for col, valeurs in ctx:
            clauses.append(f"{col} IN ({', '.join('?' * len(valeurs))})")
            params.extend(valeurs)
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", params

    def _agregat(self, agregat: str, ctx: Contexte):
        cle = (agregat, ctx)
        if cle not in self._memo:
            where, params = self._where(ctx)
            valeur = self.con.execute(f"SELECT {AGREGATS[agregat]} FROM v{where}", params).fetchone()[0]
            self._memo[cle] = None if (agregat == "nb" and not valeur) else valeur
        return self._memo[cle]

    def _precharge(self, ctx: Contexte, groupes: list[str]) -> None:
        """Calcule tous les agrégats simples par groupe en une requête et remplit le cache."""
        where, params = self._where(ctx)
        cols = ", ".join(groupes)
        exprs = ", ".join(AGREGATS.values())
        for ligne in self.con.execute(f"SELECT {cols}, {exprs} FROM v{where} GROUP BY {cols}", params).fetchall():
            ctx_ligne = ctx
            for col, val in zip(groupes, ligne[: len(groupes)]):
                ctx_ligne = _avec(ctx_ligne, col, (val,))
            for agregat, valeur in zip(AGREGATS, ligne[len(groupes):]):
                self._memo[(agregat, ctx_ligne)] = None if (agregat == "nb" and not valeur) else valeur

    def _annee_courante(self, ctx: Contexte) -> int:
        """MAX ( dim_date[annee] ) : la dernière année du contexte, ou la dernière du modèle sans filtre d'année."""
        return max(dict(ctx).get("annee", self.annees))

    def _medianes_publiables(self, ctx_sans_commune: Contexte) -> list[float]:
        if ctx_sans_commune not in self._rangs:
            where, params = self._where(ctx_sans_commune)
            lignes = self.con.execute(
                f"SELECT COUNT(*), MEDIAN(prix_m2) FROM v{where} GROUP BY nom_commune", params
            ).fetchall()
            self._rangs[ctx_sans_commune] = [med for nb, med in lignes if nb >= self.seuil and med is not None]
        return self._rangs[ctx_sans_commune]

    # --- Mesures ----------------------------------------------------------------------------------------------

    def valeur(self, mesure: str, ctx: Contexte):
        if mesure in MESURES_SIMPLES:
            return self._agregat(MESURES_SIMPLES[mesure], ctx)
        annee = self._annee_courante(ctx)
        sans_date = _sans(ctx, COLONNES_DATE)
        match mesure:
            case "Nb ventes N-1":
                return self._agregat("nb", _avec(sans_date, "annee", (annee - 1,)))
            case "Évolution volume %":
                n1 = self.valeur("Nb ventes N-1", ctx)
                return _divise(_moins(self.valeur("Nb ventes", ctx), n1), n1)
            case "Part des maisons %":
                maisons = self._agregat("nb", _avec(ctx, "type_bien", ("Maison",)))
                return _divise(maisons, self._agregat("nb", _sans(ctx, {"type_bien"})))
            case "Prix m² médian N-1":
                return self._agregat("med_prix", _avec(sans_date, "annee", (annee - 1,)))
            case "Évolution prix m² %":
                n1 = self.valeur("Prix m² médian N-1", ctx)
                return _divise(_moins(self.valeur("Prix m² médian", ctx), n1), n1)
            case "Prix m² médian 2021":
                return self._agregat("med_prix", _avec(sans_date, "annee", (2021,)))
            case "Évolution depuis 2021 %":
                if annee <= 2021:
                    return None
                depart = self.valeur("Prix m² médian 2021", ctx)
                return _divise(_moins(self.valeur("Prix m² médian", ctx), depart), depart)
            case "Seuil de publication":
                return self.seuil
            case "Prix m² médian publiable":
                nb = self.valeur("Nb ventes", ctx)
                return self.valeur("Prix m² médian", ctx) if nb is not None and nb >= self.seuil else None
            case "Prix m² médian Hérault":
                return self._agregat("med_prix", _sans(ctx, {"nom_commune"}))
            case "Écart à l'Hérault %":
                publiable = self.valeur("Prix m² médian publiable", ctx)
                if publiable is None:
                    return None
                rapport = _divise(publiable, self.valeur("Prix m² médian Hérault", ctx))
                return None if rapport is None else rapport - 1
            case "Rang prix commune":
                publiable = self.valeur("Prix m² médian publiable", ctx)
                if publiable is None:
                    return None
                autres = self._medianes_publiables(_sans(ctx, {"nom_commune"}))
                return 1 + len({m for m in autres if m > publiable})
        raise RequeteInvalide(f"mesure inconnue : {mesure}")

    # --- Requête complète ---------------------------------------------------------------------------------------

    def resoudre_commune(self, nom: str) -> str:
        cle = _normalise(nom)
        if cle in self._index_communes:
            return self._index_communes[cle]
        proches = difflib.get_close_matches(cle, self._index_communes, n=3, cutoff=0.8)
        suggestion = f" Communes proches : {', '.join(self._index_communes[p] for p in proches)}." if proches else ""
        raise RequeteInvalide(
            f"La commune « {nom} » n'est pas dans le modèle, qui ne couvre que les {len(self.communes)} communes "
            f"de l'Hérault ayant enregistré une vente de logement.{suggestion}"
        )

    def valider(self, requete: dict) -> dict:
        mesures = list(dict.fromkeys(requete.get("mesures") or []))
        tri = requete.get("tri") or {}
        mesure_tri = tri.get("mesure") or ""
        if mesure_tri and mesure_tri not in mesures:
            mesures.append(mesure_tri)
        if not mesures:
            raise RequeteInvalide("indiquer au moins une mesure")
        inconnues = [m for m in mesures if m not in self.mesures]
        if inconnues:
            raise RequeteInvalide(f"mesures absentes du modèle : {', '.join(inconnues)}")
        axes = list(dict.fromkeys(requete.get("axes") or []))
        if any(a not in AXES for a in axes):
            raise RequeteInvalide(f"axes possibles : {', '.join(AXES)}")
        f = requete.get("filtres") or {}
        annees = sorted(set(f.get("annees") or []))
        hors = [a for a in annees if a not in self.annees]
        if hors:
            raise RequeteInvalide(
                f"Années hors du modèle : {hors}. Le modèle couvre les ventes de {self.annees[0]} à {self.annees[-1]}, "
                "et ne contient aucune prévision."
            )
        mois = sorted(set(f.get("mois") or []))
        if any(not 1 <= m <= 12 for m in mois):
            raise RequeteInvalide("les mois vont de 1 à 12")
        types = sorted(set(f.get("types_bien") or []))
        if any(t not in self.types_bien for t in types):
            raise RequeteInvalide(f"Types de bien du modèle : {', '.join(self.types_bien)} uniquement.")
        communes = sorted({self.resoudre_commune(c) for c in f.get("communes") or []})
        limite = int(requete.get("limite") or 0)
        if limite < 0:
            raise RequeteInvalide("la limite doit être positive ou nulle")
        return {
            "mesures": mesures,
            "axes": axes,
            "filtres": {"annees": annees, "mois": mois, "communes": communes, "types_bien": types},
            "tri": {"mesure": mesure_tri, "ordre": "asc" if tri.get("ordre") == "asc" else "desc"},
            "limite": limite,
        }

    def executer(self, requete: dict) -> dict:
        r = self.valider(requete)
        f = r["filtres"]
        ctx = _ctx({"annee": tuple(f["annees"]), "mois": tuple(f["mois"]),
                    "nom_commune": tuple(f["communes"]), "type_bien": tuple(f["types_bien"])})
        groupes = [AXES[a][1] for a in r["axes"]]
        if groupes:
            where, params = self._where(ctx)
            cols = ", ".join(groupes)
            combinaisons = self.con.execute(f"SELECT DISTINCT {cols} FROM v{where} ORDER BY {cols}", params).fetchall()
            self._precharge(ctx, groupes)
        else:
            combinaisons = [()]

        lignes = []
        for combinaison in combinaisons:
            ctx_ligne = ctx
            for col, val in zip(groupes, combinaison):
                ctx_ligne = _avec(ctx_ligne, col, (val,))
            valeurs = {m: self.valeur(m, ctx_ligne) for m in r["mesures"]}
            if all(v is None for v in valeurs.values()):
                continue  # SUMMARIZECOLUMNS retire les lignes où toutes les mesures sont vides
            lignes.append({**dict(zip(r["axes"], combinaison)), **valeurs})

        if r["tri"]["mesure"]:
            m, desc = r["tri"]["mesure"], r["tri"]["ordre"] == "desc"
            lignes.sort(key=lambda ligne: (ligne[m] is None, -(ligne[m] or 0) if desc else (ligne[m] or 0)))
        total = len(lignes)
        if r["limite"]:
            lignes = lignes[: r["limite"]]

        return {
            "requete": r,
            "nb_lignes": total,
            "lignes": [self._affiche(ligne, r["mesures"]) for ligne in lignes[:MAX_LIGNES_RENVOYEES]],
            "lignes_tronquees": len(lignes) > MAX_LIGNES_RENVOYEES,
            "dax": requete_dax(r),
        }

    def _affiche(self, ligne: dict, mesures: list[str]) -> dict:
        sortie = {k: v for k, v in ligne.items() if k not in mesures}
        for m in mesures:
            sortie[m] = {"valeur": ligne[m], "affichage": formate(ligne[m], self.mesures[m].format)}
        return sortie


# --- Format et DAX -------------------------------------------------------------------------------------------


def _arrondi(valeur: float, decimales: int) -> Decimal:
    """Arrondi au plus proche, les demis s'éloignant de zéro, comme les formats Power BI."""
    return Decimal(repr(valeur)).quantize(Decimal(1).scaleb(-decimales), rounding=ROUND_HALF_UP)


def formate(valeur, format_pbi: str) -> str:
    """Applique les trois formats du modèle (#,0 / #,0 € / 0.0 %) à la française. BLANK s'affiche vide."""
    if valeur is None:
        return "(vide)"
    if "%" in format_pbi:
        nombre = _arrondi(valeur * 100, 1)
        return f"{nombre:,}".replace(",", " ").replace(".", ",") + " %"
    texte = f"{int(_arrondi(valeur, 0)):,}".replace(",", " ")
    return texte + " €" if "€" in format_pbi else texte


def _chaine_dax(valeur) -> str:
    return '"' + str(valeur).replace('"', '""') + '"' if isinstance(valeur, str) else str(valeur)


def requete_dax(r: dict) -> str:
    """Requête DAX équivalente, exécutable dans la vue Requête DAX de Power BI Desktop."""
    args = [AXES[a][0] for a in r["axes"]]
    args += [f'"{m}", [{m}]' for m in r["mesures"]]
    table = "SUMMARIZECOLUMNS (\n        " + ",\n        ".join(args) + "\n    )"
    f = r["filtres"]
    filtres = [
        f"TREATAS ( {{ {', '.join(_chaine_dax(v) for v in vals)} }}, {colonne} )"
        for vals, colonne in (
            (f["annees"], "dim_date[annee]"),
            (f["mois"], "dim_date[mois]"),
            (f["communes"], "dim_commune[nom_commune]"),
            (f["types_bien"], "dim_type_bien[type_bien]"),
        )
        if vals
    ]
    if filtres:
        table = "CALCULATETABLE (\n    " + table + ",\n    " + ",\n    ".join(filtres) + "\n)"
    tri = r["tri"]["mesure"]
    sens = "DESC" if r["tri"]["ordre"] == "desc" else "ASC"
    if r["limite"] and tri:
        table = f"TOPN (\n    {r['limite']},\n    {table},\n    [{tri}], {sens}\n)"
    ordre = f"[{tri}] {sens}" if tri else ", ".join(AXES[a][0] for a in r["axes"])
    return "EVALUATE\n" + table + (f"\nORDER BY {ordre}" if ordre else "")
