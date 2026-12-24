# Borne de Fuveau

Mesure la disponibilité des deux prises CCS 150 kW de la borne IZIVIA FAST du McDonald's de Fuveau.

- `index.html` : état en direct (libre ou occupée), lu par le navigateur
- `borne_fuveau.py` : relevé et page de statistiques
- `historique/` : relevés, un fichier par mois (heure du relevé, prise, état, heure du dernier changement)
- `.github/workflows/releve.yml` : relevé automatique toutes les 10 minutes environ

Source : base nationale IRVE dynamique, transport.data.gouv.fr. Projet personnel, sans lien avec Izivia.
