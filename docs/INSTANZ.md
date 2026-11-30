# storage-api auf einer Instanz

Stand 30.11.2026. Dieses Dokument wächst abschnittsweise. Vollständig beschrieben ist bisher nur das Einrichten von Dienstschlüsseln (#4359). Die übrigen Abschnitte (Zweck, Abhängigkeiten, Konfiguration je Wert, Einrichten, Prüfen, Rückweg des ganzen Dienstes) folgen mit #4361.

## Dienstschlüssel mit Routenprofil

Ein Dienst einer Instanz, etwa die project-api, braucht einen Schlüssel der storage-api **derselben Instanz**. Der Schlüssel darf nur die Wege seines Routenprofils gehen (`storage/route_profiles.py`). Angelegt wird er mit `scripts/service_keys.py`, nie per Hand in der Datenbank.

| Profil | Was der Schlüssel darf | `--scope` |
|---|---|---|
| `project-uploader` | private Uploads (auch `PUT /storage/upload-stream`), an eigene Scopes oder Agenten-Scopes binden, eigene Dateien signieren | Pflicht, ein oder mehrere exakte Scopes, z. B. `project-api:canvas` |
| `youtube-uploader` | private Uploads für die youtube-api | keiner |
| `ingest` | private Uploads an Agenten- und Comm-Scopes | keiner |
| `chat-signer` | Anhänge im Chat (content-api, 6689/I2): eigene Datei eines Menschen oder Agenten an genau einen `chat:<kanal-id>` binden, wieder lösen, alle Bindungen eines Kanals entfernen, `chat:` als einziger Schlüssel signieren | keiner nötig; der Befehl setzt fest `chat:*` und `--publish chat` |

Ein Scope ist ein genauer Name oder `<art>:*` für eine Art, die dem Profil gehört (heute nur `chat:*` bei `chat-signer`). Andere Platzhalter lehnt der Befehl mit `invalid_scope` ab. `--publish <art>` trägt die Ziel-Art des Bindungsschritts am Schlüssel ein (Spalte `publish_families`).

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

- Nur die vier Profile oben.
- Der Befehl braucht Zugriff auf die Datenbank der storage-api und Schreibrecht auf die Zieldatei. Er läuft also auf dem Rechner der storage-api. Liegt der Dienst auf einem anderen Rechner, wird die Datei dorthin übertragen, ohne dass der Wert in eine Nachricht kommt.

## Bindungsschritt und reservierte Scope-Arten (6689/I2)

Ein Dienst, der die Anmeldung eines Menschen oder Agenten geprüft hat, bindet dessen **eigene** Datei an genau ein Ziel: `POST /storage/grants/share`.

- `from_scope` ist der Scope der Quelle, oder bei Menschen `from_person` mit der kanonischen Mail. Die storage-api macht daraus `cloud-user:<storage-benutzer-id>`.
- `to_scopes` ist genau ein Ziel.
- Welche Ziel-Arten ein Schlüssel binden darf, steht in `tenant_api_keys.publish_families`, heute `content-post` und `chat`. Die erlaubten Quellen je Art stehen in `storage/scope_rules.py`.
- Die Bindung ist immer nur lesend. Die Antwort nennt `from_scope` und `file` (Name, Typ, Größe).
- Abgelehnt mit 403:
  - fehlende Ziel-Art (`publish_not_allowed`);
  - eine nur geteilte Datei (`not_own_file`);
  - eine verschlüsselte Datei (`encrypted_publish_not_allowed`);
  - eine nicht gebundene Quelle oder unbekannte Mail (`not_granted`).

**Reservierte Arten:** `chat:` gehört dem Profil `chat-signer`. Jeder andere Schlüssel bekommt 403 `scope_reserved` bei sign, share, unshare, move, lookup, drop und bei `/storage/objects/{id}/grants`, auch ein Schlüssel ohne Eingrenzung. Beim Hochladen nimmt kein Weg einen reservierten `grant_scope` an.

**Lösen:**
- Einzeln über `POST /storage/grants/unshare {tenant, object_id, from_scope, scopes}`.
- Alles eines Scopes über `POST /storage/grants/drop {tenant, scope}`. Die Antwort ist `{scope, dropped}`. Gelöscht wird genau dieser Scope an Objekten des Mandanten, ohne Weitergabe-Kaskade. Die Dateien selbst bleiben bei ihren Besitzern.
- Tor wie bei move: `sign_tenants` des Schlüssels, ohne `X-On-Behalf-Of`. Ein eingegrenzter Schlüssel löst nur innerhalb seiner Scopes.

**Konfiguration:** `publish_families` setzt der Betreiber bzw. `service_keys.py`. Die Migration legt die Spalte an und überträgt dabei einmalig `may_publish_to_post=1` nach `publish_families=content-post`. Die alte Spalte bleibt für den vorigen Stand liegen; ihr Abbau steht in einem eigenen Issue.

**Prüfen:** `tests/test_publish_chat_6689.py` und `tests/test_service_keys_chat_6689.py`, live wie im Paket 6689/I2 gemeldet.

**Rückweg:** Release zurück. Der vorige Stand liest `may_publish_to_post`, das unverändert gesetzt bleibt. Die neue Spalte ignoriert er. Bindungen an `chat:` bleiben in der Tabelle. Der `chat-signer`-Schlüssel kann sie danach nicht mehr signieren, weil der vorige Stand `chat:*` nicht kennt. Die Reservierung fällt dabei weg: Ein nicht eingegrenzter Signierschlüssel (cloud-api, comm-api) könnte `chat:` dann wieder signieren. Vor einem Rückweg, während der Chat schon live ist, deshalb den Chat-Schalter ausschalten.

Zuletzt geprobt: 30.11.2026 auf arkserver. Zurück auf 9410fa8 um 17:56:46Z, Health grün 17:57:06Z; wieder vor auf bc6408f um 17:57:13Z, Health grün 17:57:18Z. Danach war die Reservierung wieder aktiv (cloud-api-Signierschlüssel auf `chat:` 403 `scope_reserved`).

**Grenzen:** `/kg/search` beachtet keine Bindungen. Anhänge über Instanzgrenzen gehen nur über die Brücke (Projekt 37, Stufe B).
