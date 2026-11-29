# storage-api auf einer Instanz

Stand 29.11.2026. Dieses Dokument wächst abschnittsweise. Vollständig beschrieben ist bisher nur das Einrichten von Dienstschlüsseln (#4359). Die übrigen Abschnitte (Zweck, Abhängigkeiten, Konfiguration je Wert, Einrichten, Prüfen, Rückweg des ganzen Dienstes) folgen mit #4361.

## Dienstschlüssel mit Routenprofil

Ein Dienst einer Instanz, etwa die project-api, braucht einen Schlüssel der storage-api **derselben Instanz**. Der Schlüssel darf nur die Wege seines Routenprofils gehen (`storage/route_profiles.py`). Angelegt wird er mit `scripts/service_keys.py`, nie per Hand in der Datenbank.

| Profil | Was der Schlüssel darf | `--scope` |
|---|---|---|
| `project-uploader` | private Uploads (auch `PUT /storage/upload-stream`), an eigene Scopes oder Agenten-Scopes binden, eigene Dateien signieren | Pflicht, ein oder mehrere exakte Scopes, z. B. `project-api:canvas` |
| `youtube-uploader` | private Uploads für die youtube-api | keiner |
| `ingest` | private Uploads an Agenten- und Comm-Scopes | keiner |

Andere Profile (`portal-signer`, `post-signer`, `cloud-node`) brauchen zusätzliche Rechte (`may_*`, `is_service`). Sie legt der Befehl nicht an, sie bleiben Sache des Betreibers.

### Anlegen

Auf dem Rechner der storage-api, als root, mit der Umgebung des Dienstes (mindestens `DATABASE_URL`). Env-Dateien werden mit `set -a; .` geladen, nie mit `env $(cat …)`, denn das legt Geheimnisse in eine Kommandozeile.

```bash
sudo bash -c '
  set -euo pipefail
  set -a; . /etc/storage-api/secrets.env; set +a
  export DATABASE_URL="$(systemctl show storage-api -p Environment --value | tr " " "\n" | sed -n "s/^DATABASE_URL=//p")"
  cd /var/www/api-storage.arkturian.com
  ./venv/bin/python scripts/service_keys.py create \
    --profile project-uploader --tenant <mandant> --scope project-api:canvas \
    --label "project-api: Project Canvas uploads" \
    --env-file /etc/project-api/dienst.env --var PROJECT_API_STORAGE_SCHLUESSEL
'
```

Pfade und der Name der Unit sind die von arkserver. Auf einer Kundeninstanz gelten deren Pfade.

- Der Wert landet **nur** in der Zieldatei. Eine neue Datei bekommt 0600. Eine bestehende behält Besitzer und Gruppe, verliert alle Rechte für andere sowie das Schreibrecht der Gruppe, und wird vorher als `<datei>.bak-<UTC>` (0600) gesichert.
- Ausgabe ist eine JSON-Zeile auf stdout mit `action` (`created`, `unchanged`, `rotated`), Fingerabdruck (erste 12 Hex von sha256) und Länge. Den Wert gibt der Befehl nie aus.
- Exit 0 = erledigt, 2 = abgelehnt (Feld `code`), 1 = Fehler.
- Ein zweiter Lauf ändert nichts (`unchanged`), solange die Variable einen aktiven Schlüssel mit genau diesem Profil, Mandanten und Scope hält.
- Steht in der Variable etwas anderes, lehnt der Befehl ab (`var_in_use`). Ersetzen nur mit `--rotate`.
- Der Mandant muss auf der Instanz bestehen (`tenant_unknown`). Ein Profilschlüssel wird nie `default_api_key` des Mandanten.
- Danach den Dienst neu starten, der die Datei liest (hier `project-api`).

### Prüfen

```bash
./venv/bin/python scripts/service_keys.py list --tenant <mandant>
```

Zeigt je Profilschlüssel Zeile, Profil, Scopes, Zustand, Fingerabdruck, Länge und letzte Nutzung. Ob der Dienst den Schlüssel nutzt, zeigt `last_used_at` nach dem ersten Upload.

### Rückweg

- Schlüssel tauschen: `create … --rotate`. Der neue Wert ersetzt den alten in der Datei, der alte Schlüssel wird deaktiviert.
- Schlüssel zurücknehmen: `service_keys.py revoke --fp <fingerabdruck>`. Er wird deaktiviert, nicht gelöscht. Schlüssel ohne Routenprofil nimmt der Befehl nicht an.
- Zieldatei zurück: die Sicherung `<datei>.bak-<UTC>` zurückkopieren.
- Code zurück: Der Befehl wird vom laufenden Dienst nicht geladen. Ein Rückweg des Releases ändert an bestehenden Schlüsseln nichts.

Zuletzt geprobt: 29.11.2026 auf arkserver (Release und Rückweg siehe #4359).

### Grenzen

- Nur die drei Profile oben.
- Der Befehl braucht Zugriff auf die Datenbank der storage-api und Schreibrecht auf die Zieldatei. Er läuft also auf dem Rechner der storage-api. Liegt der Dienst auf einem anderen Rechner, wird die Datei dorthin übertragen, ohne dass der Wert in eine Nachricht kommt.
