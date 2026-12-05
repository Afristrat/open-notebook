# Preuves de déploiement Higgs régional dans Diwan

Vérification du 5 décembre 2026. Code déployé : `8c5087bafcae0a8af838cc47e3319b586c7365ba`, branche `deploy-coolify`. Déploiement Coolify `1w6vukitll87djrvcs4whhtj` terminé à 17:30:42 UTC. L'image du conteneur actif porte ce commit.

- Backend : 1 379 tests réussis, sans avertissement ; Ruff sans erreur ; mypy sans erreur sur 205 fichiers avec les versions du lockfile.
- Interface : lint et TypeScript sans erreur, 42 tests réussis, build Next.js réussi. Aide à la voix automatique traduite dans les 14 langues de l'interface.
- Neuf générations réelles avec le raccordement corrigé : français France/Québec, anglais États-Unis/Royaume-Uni/Canada, espagnol Espagne/Mexique/Argentine et arabe standard. Les transcriptions ASR reprennent les textes demandés. Les paramètres et fichiers sont conservés dans le volume Diwan sous `data/podcasts/validation-higgs-regions-20261205/`.
- `GET https://diwan.ai-mpower.com/api/languages` : HTTP 200, exactement les neuf variantes ; la darija est exclue. Le catalogue vient du moteur configuré, sans nouvelle copie d'adresse ni de clé.
- Fenêtre Playwright visible : neuf options vues dans le sélecteur de langue ; le sélecteur de moteur vocal ne propose que Higgs ; les nouveaux intervenants ont `voice_id=auto` et une explication de l'accent. Aucun profil utilisateur n'a été enregistré ou modifié pendant ce contrôle.
- Worker déployé : épisode de validation `episode:rxdi7o3vt9owu8ll98y8`, commande `command:ve8hpotjk4iqpfe712sg`, terminée. Langue `en-GB`, voix demandée `auto`, moteur Higgs. L'instantané conserve la variante même si le profil vivant reste français.
- Audio de cet épisode : MP3 réel de 6,56 secondes, servi par `GET /api/podcasts/episodes/episode%3Arxdi7o3vt9owu8ll98y8/audio`. Requête partielle : HTTP 206, `audio/mpeg`, 1 024 octets. Lecture muette avancée à 0,77 seconde, aucune erreur du lecteur. Whisper local confirme : « Good morning. Could you bring a bottle of water to the office? We will review the schedule after 9. »
- L'épisode de validation est conservé en brouillon, sans publication ni envoi à Saqr. Les profils et choix de voix existants restent intacts.

Les accents restent `accent_validation=pending` : le succès technique et la transcription ne constituent pas une validation native de l'accent. Aucun filtre supplémentaire de respiration ou de débit n'a été imposé aux productions existantes.

Le diagnostic initial qui sélectionnait le champ `credential` a été refusé par le contrôle automatique. Il a été réalisé sans ce champ ; aucune clé ni valeur de secret n'a été affichée, copiée dans le code ou modifiée.
