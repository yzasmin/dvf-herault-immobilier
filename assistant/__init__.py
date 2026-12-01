"""Assistant conversationnel sur le modèle sémantique Power BI DVF Hérault.

Claude ne choisit que parmi les mesures et les colonnes déclarées dans le modèle (TMDL) : il n'écrit ni SQL
ni DAX. La requête qu'il compose est exécutée par `moteur.py`, qui reproduit le calcul des mesures DAX sur
les mêmes tables (DuckDB) et produit aussi la requête DAX équivalente, à coller dans Power BI.
"""
