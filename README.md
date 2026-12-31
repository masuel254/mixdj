# DJMix

Une appli web pour mixer ses propres MP3 comme un DJ de boîte de nuit, directement dans le navigateur (iPhone compris).

## Ce qu'elle fait

- **Deux platines** A et B avec forme d'onde, tempo (±12 %), SYNC (calage du tempo et des temps), nudge, retour au début.
- **Égaliseur 3 bandes** avec KILL, **filtre** passe-bas / passe-haut, volume, **crossfader**.
- **Pads d'effets** par platine : boucle 1 et 4 temps, roll ¼, écho calé sur le tempo, flanger, gate, arrêt vinyle, backspin.
- **Effets de club** : corne, sirène, montée (riser), laser, drop.
- **Analyse des BPM** de chaque morceau et repérage des temps.
- **Mix** : enchaîne la playlist tout seul, cale le tempo, et choisit une transition (fondu avec échange des basses, filtre, écho, arrêt vinyle, montée + drop, backspin).
- **Mix IA** : le serveur analyse la playlist, une IA choisit l'ordre et les transitions. **Quick Mix IA** : seulement le meilleur passage de chaque titre.
- **Ordre des titres** : à la suite, aléatoire, ou plus adapté (la meilleure transition).
- **Écarter un titre** : toucher les barres violettes à gauche du titre. Grises, il n'est pas joué, avant comme pendant le mix, dans tous les modes. Le MP3 n'est pas effacé, et tout redevient violet quand on change de dossier.
- **iPad, ordinateur et iPhone à l'horizontale** : platines en bandeau en haut, liste des titres dessous. L'iPhone à la verticale garde sa disposition.

## Utiliser les MP3 de la Freebox

Dans Réglages, coller le lien de partage Freebox (`…freeboxos.fr/share/…`) et l'adresse du serveur DJMix. L'appli liste les titres et ne télécharge chaque MP3 que juste avant de le jouer, par le serveur (qui garde une copie sur le VPS) ; le relais n8n sert de secours. « Préparer la route » télécharge à l'avance les prochains titres pour la voiture. L'appli s'ouvre aussi sans réseau (service worker `sw.js`).

## Mise en ligne

Fichiers statiques (`index.html`, `manifest.webmanifest`, `icons/`) : GitHub Pages depuis la branche `main`, dossier racine. L'icône d'écran d'accueil est `icons/icon-180.png`.

## Versions et mises à jour

La version est écrite à deux endroits, toujours identiques : `VERSION` (et la liste `CHANGES`) dans `index.html`, et `version.json`. L'appli lit `version.json` au démarrage, au retour sur l'écran et toutes les 5 minutes. Si la version en ligne est plus récente, elle se recharge toute seule, dès que la musique est arrêtée. Le bouton Réglages affiche la version installée et permet de lancer la recherche à la main.

## Serveur de mix (enceinte, Mix IA, Spotify)

Installation ou mise à jour sur le VPS : `bash install-serveur.sh 'https://ton-serveur' 'lien de partage Freebox'`. Le test d'installation écoute 4 titres ; ajouter `test` en 3e argument pour faire écouter tout le dossier au Mix IA. Les analyses, les durées et une copie des MP3 (6 Go au plus, jamais plus de 60 % de la place libre, réglable avec `DJMIX_FILES_MB`) sont gardées dans le volume Docker `djmix-data` : après une mise à jour, seuls les nouveaux titres sont lus sur la Freebox, avec au plus 2 connexions de fond (`DJMIX_FREEBOX_MAX`), qui laissent passer le téléphone en premier.

Playlists Spotify : le serveur lit la liste des titres d'une playlist publique (`/api/spotify?url=…`), l'appli mixe ceux qu'elle trouve dans les MP3 de la Freebox et liste les manquants.
