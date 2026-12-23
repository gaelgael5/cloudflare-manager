# cloudflare-manager

API légère pour gérer le fichier `config.yml` de `cloudflared` (tunnel Cloudflare en mode locally-managed).

## Installation

```bash
curl -fsSL https://raw.githubusercontent.com/gaelgael5/cloudflare-manager/main/install.sh | sudo bash
```

Le script :
1. Installe les dépendances système (python3, pip3, git, curl)
2. Clone ou met à jour le repo dans `/opt/cloudflare-manager`
3. Installe les dépendances Python
4. Crée `/etc/cloudflare-manager/.env` (si absent)
5. Installe et démarre le service systemd `cloudflare-manager`

---

## Configuration

Fichier : `/etc/cloudflare-manager/.env`

```env
CONFIG_YML=/etc/cloudflared/config.yml
KEYS_FILE=/etc/cloudflare-manager/keys.json
BAK_DIR=/etc/cloudflare-manager/backups
BAK_RETENTION_DAYS=30
API_PORT=8000
CLOUDFLARED_SVC=cloudflared
CLOUDFLARED_BIN=cloudflared
```

---

## Page web

Adresse : `http://<ip-de-la-machine>:8000/ui`

Elle a trois onglets : **Règles**, **Accès** (clés d'API et TOTP) et **Copie sur Git**.

Un voyant en haut de la page indique si le tunnel est démarré, arrêté ou en panne. Il est mis à jour au chargement, avec « Actualiser » et après chaque modification.

Elle permet de consulter et de filtrer les règles, de lire `config.yml` en brut, de le faire vérifier par `cloudflared tunnel ingress validate` et d'ajouter une règle. Elle permet aussi de créer des clés d'API (nom, droits et durée : 3 mois, 6 mois, 1 an ou sans expiration) ; la clé n'est affichée qu'une fois. Règles et clés peuvent y être supprimées, après confirmation. L'ajout d'une règle passe par les mêmes vérifications que l'API.

**Première connexion** : la page demande de choisir un identifiant et un mot de passe. Ils sont enregistrés dans `/etc/cloudflare-manager/.env` (`UI_USER` et `UI_PASSWORD_HASH`), le mot de passe uniquement sous forme de hash.

> Le premier visiteur crée le compte : ouvrez la page dès la fin de l'installation. La création est refusée à travers le tunnel Cloudflare, elle doit se faire depuis le réseau local.

**Mot de passe oublié** : supprimez les lignes `UI_USER` et `UI_PASSWORD_HASH` de `.env`, puis rouvrez la page.

---

## Gestion des API keys (localhost uniquement)

Ces endpoints ne sont accessibles **que depuis la machine locale**.

### Créer une API key

```bash
curl -s -X POST http://127.0.0.1:8000/admin/keys \
  -H "Content-Type: application/json" \
  -d '{"label": "agflow", "duration": "6m", "rights": ["read", "add"]}'
```

`duration` (facultatif) : `3m`, `6m`, `1y` ou `infinite` (par défaut).

`rights` (facultatif, tous les droits par défaut) : une action refusée répond `403`.

| Droit | Autorise |
|---|---|
| `read` | `GET /ingress` |
| `add` | `POST /ingress` |
| `update` | `PUT /ingress/{hostname}` |
| `delete` | `DELETE /ingress/{hostname}` |

Les droits sont enregistrés avec la clé dans `keys.json`. Une clé créée avant leur ajout garde tous les droits.

Réponse :
```json
{
  "label": "agflow",
  "key": "xxxxxxxx-xxxx-4xxx-xxxx-xxxxxxxxxxxx",
  "active": true,
  "expires_at": "2027-06-23T09:30:00+00:00",
  "rights": ["read", "add"]
}
```

> **La clé n'est affichée qu'une seule fois. Conservez-la.**

### Lister les API keys

```bash
curl -s http://127.0.0.1:8000/admin/keys
```

### Désactiver une API key

```bash
curl -s -X PATCH http://127.0.0.1:8000/admin/keys/agflow/deactivate
```

### Réactiver une API key

```bash
curl -s -X PATCH http://127.0.0.1:8000/admin/keys/agflow/activate
```

### Supprimer une API key

```bash
curl -s -X DELETE http://127.0.0.1:8000/admin/keys/agflow
```

---

## Endpoints /ingress

Tous les endpoints `/ingress` nécessitent un header `Authorization: Bearer <key>`.

### Voir tout le fichier config.yml

```bash
curl -s http://localhost:8000/ingress \
  -H "Authorization: Bearer <key>"
```

### Voir une règle spécifique

```bash
curl -s http://localhost:8000/ingress/wiki-projet1.yoops.org \
  -H "Authorization: Bearer <key>"
```

### Ajouter une règle

```bash
curl -s -X POST http://localhost:8000/ingress \
  -H "Authorization: Bearer <key>" \
  -H "Content-Type: application/json" \
  -d '{
    "hostname": "wiki-projet1.yoops.org",
    "service": "http://192.168.10.50:3000"
  }'
```

Avec options avancées :

```bash
curl -s -X POST http://localhost:8000/ingress \
  -H "Authorization: Bearer <key>" \
  -H "Content-Type: application/json" \
  -d '{
    "hostname": "app-projet2.yoops.org",
    "service": "https://192.168.10.51:8443",
    "path": "^/api",
    "originRequest": {
      "noTLSVerify": true,
      "connectTimeout": "10s"
    }
  }'
```

### Mettre à jour une règle (remplace entièrement)

```bash
curl -s -X PUT http://localhost:8000/ingress/wiki-projet1.yoops.org \
  -H "Authorization: Bearer <key>" \
  -H "Content-Type: application/json" \
  -d '{
    "hostname": "wiki-projet1.yoops.org",
    "service": "http://192.168.10.50:3001"
  }'
```

> Les propriétés absentes du payload sont supprimées de la règle.

### Supprimer une règle

```bash
curl -s -X DELETE http://localhost:8000/ingress/wiki-projet1.yoops.org \
  -H "Authorization: Bearer <key>"
```

### Vérifications avant et après chaque modification

1. **Ordre** : cloudflared applique la première règle qui correspond. Une nouvelle règle est donc placée avant le joker (ex. `*.yoops.org`) qui la masquerait.
2. **Validation** : la config est validée par `cloudflared tunnel ingress validate`. En cas d'erreur : `422`, rien n'est écrit.
3. **Cible** (ajout et mise à jour) : l'hôte et le port de `service` doivent accepter une connexion. Sinon : `422`, rien n'est écrit. Pour déclarer une règle avant de démarrer le service, ajouter `?force=true` à l'URL.
4. **Retour arrière** : si cloudflared ne redémarre pas, l'ancienne config est restaurée et l'API répond `500`.

Un redémarrage du tunnel est **toujours** précédé de cette validation, retour arrière compris. Si elle échoue, le service n'est pas redémarré.

---

## Accès d'un agent par code TOTP

Pour un script, utilisez une clé d'API. Pour un agent, donnez plutôt un code à 6 chiffres : il ouvre un accès de 10 minutes, limité à `/ingress`.

**Initialisation** : page `/ui`, onglet « Accès », section « Code pour les agents (TOTP) ». Scannez le QR code, puis confirmez avec le code affiché. « Réinitialiser » remplace l'ancien secret et coupe les accès en cours.

**Utilisation par l'agent** : échanger le code contre un jeton, puis l'utiliser comme une clé d'API.

```bash
curl -s -X POST http://localhost:8000/auth/totp \
  -H "Content-Type: application/json" \
  -d '{"code": "123456"}'
```

```json
{"token": "xxxxxxxx", "token_type": "Bearer", "expires_in": 600}
```

- Un code ne sert qu'une fois. Il est accepté pendant au moins une minute.
- Après 5 codes faux, l'échange est bloqué 15 minutes. Les clés d'API continuent de marcher.
- La machine doit être à l'heure.

---

## Copie sur Git

Après chaque modification réussie, `config.yml` est envoyé dans un dépôt Git **privé**. Si le tunnel ne redémarre pas, rien n'est envoyé.

Mise en place, dans la page `/ui`, onglet « Copie sur Git » :

1. Saisir l'adresse du dépôt. Un dépôt GitHub public est refusé.
2. Copier la clé affichée dans les *Deploy keys* du dépôt, en cochant « Allow write access ».
3. Cliquer sur « Envoyer sur Git ».

Si le dépôt est injoignable, la modification reste en place et partira avec l'envoi suivant. Le bouton « Envoyer sur Git » sert aussi après une modification faite à la main.

Le fichier secret du tunnel (`credentials-file`) n'est jamais envoyé : gardez-en une copie en lieu sûr.

Pour arrêter l'envoi, supprimer la ligne `GIT_REPO` de `.env`.

---

## Backups

Avant chaque modification, le fichier `config.yml` est sauvegardé dans :

```
/etc/cloudflare-manager/backups/config.yml.2026-05-21T14-32-00.bak
```

Les backups de plus de `BAK_RETENTION_DAYS` jours (défaut 30) sont supprimés automatiquement.

Pour restaurer manuellement :

```bash
cp /etc/cloudflare-manager/backups/config.yml.2026-05-21T14-32-00.bak \
   /etc/cloudflared/config.yml
systemctl restart cloudflared
```

---

## Propriétés disponibles par règle

| Propriété | Type | Description |
|---|---|---|
| `hostname` | string | Hostname public (ex: `app.yoops.org`) |
| `service` | string | Cible interne (ex: `http://192.168.10.x:8080`) |
| `path` | string | Regex sur le path (optionnel) |
| `originRequest.noTLSVerify` | bool | Désactive la vérification TLS |
| `originRequest.connectTimeout` | string | Timeout TCP (ex: `10s`) |
| `originRequest.tlsTimeout` | string | Timeout TLS (ex: `10s`) |
| `originRequest.httpHostHeader` | string | Force le header Host |
| `originRequest.http2Origin` | bool | Connexion HTTP/2 vers l'origine |
| `originRequest.originServerName` | string | Hostname attendu dans le certificat |

---

## Gestion du service

```bash
systemctl status cloudflare-manager
systemctl restart cloudflare-manager
journalctl -u cloudflare-manager -f
```

---

## Mise à jour

```bash
curl -fsSL https://raw.githubusercontent.com/gaelgael5/cloudflare-manager/main/install.sh | sudo bash
```

Le script détecte le repo existant et fait un `git pull`.
