# storage-api auf einer Instanz

Stand 30.11.2026. Dieses Dokument wächst abschnittsweise. Vollständig beschrieben ist bisher nur das Einrichten von Dienstschlüsseln (#4359). Die übrigen Abschnitte (Zweck, Abhängigkeiten, Konfiguration je Wert, Einrichten, Prüfen, Rückweg des ganzen Dienstes) folgen mit #4361.

## Dienstschlüssel mit Routenprofil

Ein Dienst einer Instanz, etwa die project-api, braucht einen Schlüssel der storage-api **derselben Instanz**. Der Schlüssel darf nur die Wege seines Routenprofils gehen (`storage/route_profiles.py`). Angelegt wird er mit `scripts/service_keys.py`, nie per Hand in der Datenbank.

| Profil | Was der Schlüssel darf | `--scope` |
|---|---|---|
| `project-uploader` | private Uploads (auch `PUT /storage/upload-stream`), an eigene Scopes oder Agenten-Scopes binden, eigene Dateien signieren. Mit `aufgabe:*` und `--publish aufgabe` (6725/I2) zusätzlich Anhänge an Aufgaben: Bindungsschritt an genau ein `aufgabe:<id>`, lösen, entfernen und genau diese Dateien signieren | Pflicht, ein oder mehrere exakte Scopes, z. B. `project-api:canvas`; dazu optional `aufgabe:*` |
| `youtube-uploader` | private Uploads für die youtube-api | keiner |
| `ingest` | private Uploads an Agenten- und Comm-Scopes | keiner |
| `ki-ablage` | api-ai (6701/I21): Ergebnisse privater Konten **verschlüsselt im Auftrag der Inhaberin** ablegen (`X-On-Behalf-Of` Pflicht, `encrypted=true`, `private=true`, `is_public=false`, `reuse_existing=false`, `ai_mode` nur `none`), optional an ein Agenten-Scope gebunden. Nur `POST /storage/upload`: kein Lesen, Listen, Löschen, Signieren. Der Befehl setzt `is_service`, weil `X-On-Behalf-Of` sonst nicht geht; Profil und Upload-Prüfung halten das auf das Ablegen beschränkt. Unverschlüsselt oder ohne `X-On-Behalf-Of`: 403 `ingest_upload_refused`. Test: `tests/test_ki_ablage_6701_i21.py` | keiner |
| `rundgang` | nächtlicher Kundenrundgang ohne KI auf den Runnern am Kern (Projekt 54/I2, #5661), eigenes Maschinenkonto `rundgang.<mandant>@api`. Genau drei Wege: `POST /storage/upload` (nur `private=true`, `is_public=false`, `reuse_existing=false`, `ai_mode` nur `none`, `analyze=false`, Felder `file`, `original_filename`, `context`, höchstens ein `grant_scope` der Form `cloud-session:<Agent>`; kein `ttl_hours`, also ohne Ablauf; sonst 403 `ingest_upload_refused`), `GET /storage/list` (nur eigene Objekte), `GET /storage/media/{id}` (eigene Dateien zurücklesen). Kein Signieren, Löschen, Grants, nichts öffentlich. Ablage des Werts am Kern: systemd-creds `/etc/kundenrundgang/tresor/kern_storage_schluessel.cred` (Cloud-Operator). Test: `tests/test_rundgang_5661.py` | keiner |
| `chat-signer` | Anhänge im Chat (content-api, 6689/I2): eigene Datei eines Menschen oder Agenten an genau einen `chat:<kanal-id>` binden, wieder lösen, alle Bindungen eines Kanals entfernen, `chat:` als einziger Schlüssel signieren | keiner nötig; der Befehl setzt fest `chat:*` und `--publish chat` |
| `post-signer` | Beiträge (content-api, #7025): `content-post:*` im eigenen Mandanten signieren, Dateien eines Menschen für ihn an einen Beitrag binden und lösen (`X-On-Behalf-Of`), eigene Dateien eines Agenten an einen Beitrag veröffentlichen | keiner nötig; der Befehl setzt fest `content-post:*` und `--publish content-post`, dazu `is_service` |
| `personen-ablage` | Ein Dienst mit dem Token eines Menschen (content-api für Kanäle #7056, drive-api #7057) legt dessen eigene Datei für ihn ab: nur `POST /storage/principals/ensure` (nur für die Person im Kopf) und `PUT /storage/upload-stream`, immer mit `X-On-Behalf-Of`. Privat, ohne KI, ohne Ablauf, höchstens 250 MB (Alex 16.12.2026; 413 `upload_too_large`), kein `grant_scope`, `collection_id` oder `ttl_hours`: die storage-api bindet `cloud-user:<id>` der Person selbst (`upload`), danach geht `/grants/share` mit `from_person`. Private Konten werden schon beim Empfang verschlüsselt. `X-Content-SHA256` wird geprüft. | keiner; `is_service` setzt der Befehl |
| `portal-dienst` | cloud-api einer Kundeninstanz (#4821, Entscheid Cloud 7f92e6b9): die privaten Dateien eines Menschen im Portal (`/api/media`, Freigaben an Menschen), **jeder Aufruf mit `X-On-Behalf-Of`**, sonst 403 `on_behalf_required`. Genau fünf Wege: `POST /storage/principals/ensure`, `POST /storage/upload` (nur `private=true`, nie öffentlich, keine Stufe, sonst 403 `ingest_upload_refused`), `GET /storage/media/{id}`, `GET /storage/list`, `DELETE /storage/{id}`. Kein Signieren, keine Grants, kein `klartext-kopie`. Der Befehl setzt `is_service` und `may_assert_origin` (#4009). Variable der cloud-api: `STORAGE_SERVICE_API_KEY`. Test: `tests/test_portal_dienst_4821.py` | keiner |
| `pdf-themes-schreiber` | MCP-Gateway, nur für Aufrufer mit `storage:pdf-themes:schreiben` (#5611): private Dateien in die reservierte Collection `pdf-themes` hochladen (nur dorthin, nie öffentlich, ohne `grant_scope`, ohne KI, ohne `X-On-Behalf-Of`), sie auflisten, lesen und löschen; ändert nichts außerhalb der Collection | keiner |
| `pdf-themes-leser` | markdown-api der Instanz (#5611): `GET /storage/list?collection_id=pdf-themes` im eigenen Mandanten, gleich wer die Zeilen abgelegt hat, mit `checksum`; die Bytes dieser Objekte, auch private, nie verschlüsselte. Sonst nichts | keiner |

Ein Scope ist ein genauer Name oder `<art>:*` für eine Art, die dem Profil gehört (heute `chat:*` bei `chat-signer`, `content-post:*` bei `post-signer` und `aufgabe:*` bei `project-uploader`). Andere Platzhalter lehnt der Befehl mit `invalid_scope` ab. `--publish <art>` trägt die Ziel-Art des Bindungsschritts am Schlüssel ein (Spalte `publish_families`).

Andere Profile (`portal-signer`, `cloud-node`) brauchen zusätzliche Rechte (`may_*`). Sie legt der Befehl nicht an, sie bleiben Sache des Betreibers. `is_service` setzt er nur bei `ki-ablage`, `portal-dienst`, `post-signer` und `personen-ablage`, `may_assert_origin` nur bei `portal-dienst`.

**content-api einer Instanz (#7025):** `STORAGE_SIGN_KEY` mit `post-signer`, `STORAGE_CHAT_SIGN_KEY` mit `chat-signer`, je ein eigener Schlüssel der Instanz. Der Schlüssel am Kern (`/etc/content-api/storage-sign.env`) ist älter, hat kein Routenprofil und ist kein Vorbild für Kunden. Direktes Binden und Lösen (`/storage/objects/{id}/grants`) prüft für `post-signer` dieselben Grenzen wie Signieren: nur Scopes aus `sign_scopes` (`content-post:*`, sonst 403 `scope_not_allowed`) und nur Objekte eines Mandanten aus `sign_tenants` (sonst 403 `tenant_not_allowed`), vor jeder Änderung. Rückweg: zurück auf c95db39; angelegte `post-signer`-Schlüssel bleiben gültig, nur der Befehl legt sie dann nicht mehr an, und Binden/Lösen ist dann nur noch durch die Eigentümerprüfung begrenzt.

**personen-ablage (#7056/#7057):** je Dienst ein eigener Schlüssel, etwa `service_keys.py create --profile personen-ablage --tenant <mandant> --label "content-api im Auftrag" --env-file <env> --var STORAGE_PERSON_UPLOAD_KEY`. Ablauf je Datei: `principals/ensure` mit derselben Adresse wie `X-On-Behalf-Of` (sonst 403 `principal_mismatch`), dann `PUT /storage/upload-stream?filename=…[&context=…]` mit den rohen Bytes, `Content-Length` und optional `X-Content-SHA256`. Der Rumpf wird nie ganz in den Speicher gelesen. nginx vor der storage-api muss 250 MB durchlassen (Kern: `client_max_body_size 1G`, `upload-stream` 2100m). Rückweg: zurück auf c95db39 (der Stand vor #7025/#7056; ein Commit zurück enthält das Profil noch). Schlüssel mit diesem Profil bekommen dann überall 403 (`route_profile_denied`), weil c95db39 das Profil nicht kennt.

**Übernahme von Hand angelegter Schlüssel (#4821):** Steht in der Variable schon ein aktiver Schlüssel desselben Mandanten mit genau `is_service` und `may_assert_origin` und **ohne** Profil und ohne jedes weitere Recht (so die Handschlüssel auf neoit und hafner aus `scripts/portal_dienst_hand_4764.py` und der auf P3), setzt `create --profile portal-dienst` auf dieser Zeile das Profil (Aktion `narrowed`). Der Wert bleibt, die cloud-api braucht keinen Neustart. Hat der Schlüssel irgendein weiteres Recht (`may_assert_mensch`, `sign_tenants`, `acts_as_email` …), bleibt es bei `var_in_use`. **Rückweg vor einem Revert der storage-api:** Eine übernommene Zeile vorher auf `route_profile=NULL` setzen, denn eine storage-api ohne `portal-dienst` lässt einen Schlüssel mit unbekanntem Profil nichts tun. `scripts/portal_dienst_hand_4764.py` entfällt, sobald der Kundenlauf das Profil setzt.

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

- Nur die Profile in der Tabelle oben.
- `--tenant` muss als Zeile in `tenants` stehen, sonst `refused code=tenant_unknown`. Der Befehl legt nie selbst einen Mandanten an, damit ein Tippfehler keinen Geistermandanten erzeugt. **Seit #5553 legt der Start der storage-api den Mandanten der Instanz (`DEFAULT_TENANT_ID`) an**, neben `arkturian` und `oneal`, ohne `is_system` und ohne Schlüssel. Eine vorhandene Zeile bleibt, wie sie ist; eine inaktive wird wieder aktiv. Anlass: Auf ele lagen alle Objekte und Schlüssel unter `ele`, aber die Zeile fehlte, weil die Schlüssel nicht über `upsert_tenant_key` angelegt waren. Nach dem nächsten Start mit diesem Stand geht der Kundenlauf dort ohne Handarbeit. Live am Kern 9952142 seit 09.12.2026 19:13Z. Am Kern steht `DEFAULT_TENANT_ID=arkserver`, deshalb gibt es dort seither die Zeile `arkserver` (3 Objekte, kein Schlüssel); sie wirkt nur auf die Mandantenübersicht der Admin-Route. Rückweg: Revert; die Zeile in `tenants` bleibt und stört den alten Stand nicht. Zuletzt geprobt am 09.12.2026: zurück 19:14:34Z (Health grün, 1574fe9), wieder vor 19:14:45Z (Health grün, 9952142). Grenze: Mit der Zeile ist der Instanzmandant über `DELETE /tenants/{id}` löschbar wie jeder andere angelegte Mandant (geschützt sind nur `arkturian` und `oneal`). Grenze: Ein ungültiger `DEFAULT_TENANT_ID` lässt den Bootstrap wie bisher mit „Tenant bootstrap failed“ im Log scheitern.
- Der Befehl braucht Zugriff auf die Datenbank der storage-api und Schreibrecht auf die Zieldatei. Er läuft also auf dem Rechner der storage-api. Liegt der Dienst auf einem anderen Rechner, wird die Datei dorthin übertragen, ohne dass der Wert in eine Nachricht kommt.

## Bindungsschritt und reservierte Scope-Arten (6689/I2)

Ein Dienst, der die Anmeldung eines Menschen oder Agenten geprüft hat, bindet dessen **eigene** Datei an genau ein Ziel: `POST /storage/grants/share`.

- `from_scope` ist der Scope der Quelle, oder bei Menschen `from_person` mit der kanonischen Mail. Die storage-api macht daraus `cloud-user:<storage-benutzer-id>`.
- `to_scopes` ist genau ein Ziel.
- Welche Ziel-Arten ein Schlüssel binden darf, steht in `tenant_api_keys.publish_families`, heute `content-post`, `chat` und `aufgabe`. Die erlaubten Quellen je Art stehen in `storage/scope_rules.py`.
- Die Bindung ist immer nur lesend. Die Antwort nennt `from_scope` und `file` (Name, Typ, Größe).
- Abgelehnt mit 403:
  - fehlende Ziel-Art (`publish_not_allowed`);
  - eine nur geteilte Datei (`not_own_file`);
  - eine verschlüsselte Datei (`encrypted_publish_not_allowed`), außer in einen Chat (siehe unten);
  - eine nicht gebundene Quelle oder unbekannte Mail (`not_granted`).

**Agent eines privaten Kontos (#6956, Freigabe Alex 15.12.2026 zu #6762):** Er zeigt in einem Beitrag nur ein Video aus „Webseiten-Medien“. Der Aufrufer schickt seinen Scope als `from_private_agent` statt `from_scope`, mit genau einem Ziel `content-post:<id>`. Ob der Agent privat ist, weiß der Aufrufer aus dem JWT. Was das Objekt ist, prüft die storage-api (`webseiten_medien.zugelassen`): private Video-Referenz, Sicht jetzt belegt, derselbe Space und Mandant wie beim Registrieren, `zweck: webseiten-medien`.

- Jedes andere Objekt: 403 `privat_konto`. Dazu gehören unverschlüsselte Dateien aus der Zeit, bevor das Konto privat wurde. Die übrigen Ablehnungen gelten weiter.
- Ist die Sicht gerade nicht eingehängt, kommt ebenfalls 403. Vorhandene Bindungen bleiben.
- Lösen geht wie bei jedem Agenten über `grants/unshare` mit `from_scope`, ohne Prüfung des Objekts.
- Ein Stand ohne dieses Feld antwortet 422 `invalid_source` und bindet nichts. Der Aufrufer darf dann nicht auf `from_scope` ausweichen.
- **Rückweg:** voriger Commit, keine Migration.

**Verschlüsselte Dateien im Chat (#5269, Alex 06.12.2026):** Teilen im Kanal gibt die Datei für alle Mitglieder des Kanals frei. Der Bindungsschritt nimmt eine verschlüsselte Datei nur an, wenn das Ziel `chat:` ist, die Quelle ein Mensch (`cloud-user:`) und dessen Bindung `upload` (eigener Upload). Nach `content-post` oder `aufgabe`, von einem Agenten oder aus einer geteilten Bindung bleibt es 403 `encrypted_publish_not_allowed`. Signieren darf sie ein `chat-signer`-Schlüssel nur im `chat:`-Scope und nur, wenn die Bindung vom Bindungsschritt stammt (`share-ro:<quelle>`). Das leitet `_may_sign_encrypted` aus Profil und Bindung ab, eine Spalte am Schlüssel gibt es dafür nicht. Sonst gilt wie bei #3230: Link höchstens 300 s, keine Varianten (409 `encrypted_no_variants`), je Signatur eine Zeile in `storage_decrypt_log`. Beim Binden geht `encrypted_share` auf den Bus. Außerhalb des Kanals bleibt die Datei privat. Rückweg: Release zurück. Die Kanalbindungen bleiben stehen, signiert werden sie dann nicht mehr (`encrypted_sign_not_allowed`), lösen über `grants/drop`. Zuletzt geprobt: 06.12.2026 auf arkserver. Zurück auf 87944d3 um 20:52:47Z, Health grün um 20:52:51Z; wieder vor auf 0e39245 um 20:52:56Z, Health grün um 20:53:01Z. Die Worker waren beide Male aktiv.

**Reservierte Arten:** `chat:` gehört dem Profil `chat-signer`, `aufgabe:` dem Profil `project-uploader` (6725/I2). Ein project-uploader-Schlüssel ohne `aufgabe:*` (etwa der der story-api) erreicht `aufgabe:` trotzdem nicht. Jeder andere Schlüssel bekommt 403 `scope_reserved` bei sign, share, unshare, move, lookup, drop und bei `/storage/objects/{id}/grants`, auch ein Schlüssel ohne Eingrenzung. Beim Hochladen nimmt kein Weg einen reservierten `grant_scope` an.

**own_only bei project-uploader:** Ein project-uploader-Schlüssel signiert nur Dateien seines eigenen Maschinenkontos. Ausnahme seit 6725/I2: eine fremde Datei unter `aufgabe:<id>`, die sein eigener Bindungsschritt dort gebunden hat (`share-ro:` von einer Person oder einem Agenten). Auf `project-api:canvas` gilt own_only unverändert. Eigene Uploads bindet die project-api nach dem Hochladen über `POST /storage/objects/{id}/grants` an eine Aufgabe, nicht über `grant_scope`.

Projekt 43 schreibt `cloud-user:<sub_uuid>`. Gemeint ist `cloud-user:<storage-benutzer-id>`, also die Nummer aus der users-Tabelle der storage-api. Die project-api nennt Menschen deshalb über `from_person` mit ihrer Mail.

**Lösen:**
- Einzeln über `POST /storage/grants/unshare {tenant, object_id, from_scope, scopes}`.
- Alles eines Scopes über `POST /storage/grants/drop {tenant, scope}`. Die Antwort ist `{scope, dropped}`. Gelöscht wird genau dieser Scope an Objekten des Mandanten, ohne Weitergabe-Kaskade. Die Dateien selbst bleiben bei ihren Besitzern.
- Tor wie bei move: `sign_tenants` des Schlüssels, ohne `X-On-Behalf-Of`. Ein eingegrenzter Schlüssel löst nur innerhalb seiner Scopes.

**Konfiguration:** `publish_families` setzt der Betreiber bzw. `service_keys.py`. Die Migration legt die Spalte an und überträgt dabei einmalig `may_publish_to_post=1` nach `publish_families=content-post`. Die alte Spalte bleibt für den vorigen Stand liegen; ihr Abbau steht in einem eigenen Issue.

**Prüfen:** `tests/test_publish_chat_6689.py` und `tests/test_service_keys_chat_6689.py`, live wie im Paket 6689/I2 gemeldet.

**Rückweg:** Release zurück. Der vorige Stand liest `may_publish_to_post`, das unverändert gesetzt bleibt. Die neue Spalte ignoriert er. Bindungen an `chat:` bleiben in der Tabelle. Der `chat-signer`-Schlüssel kann sie danach nicht mehr signieren, weil der vorige Stand `chat:*` nicht kennt. Die Reservierung fällt dabei weg: Ein nicht eingegrenzter Signierschlüssel (cloud-api, comm-api) könnte `chat:` dann wieder signieren. Vor einem Rückweg, während der Chat schon live ist, deshalb den Chat-Schalter ausschalten. Dasselbe gilt für `aufgabe:` beim Rückweg hinter 6725/I2: Vorher die Anhänge an Aufgaben in der project-api abschalten.

Zuletzt geprobt: 30.11.2026 auf arkserver. Zurück auf 9410fa8 um 17:56:46Z, Health grün 17:57:06Z; wieder vor auf bc6408f um 17:57:13Z, Health grün 17:57:18Z. Danach war die Reservierung wieder aktiv (cloud-api-Signierschlüssel auf `chat:` 403 `scope_reserved`). Für 6725/I2: zurück auf bc6408f um 18:12:34Z, Health grün 18:12:39Z; wieder vor auf a6b2f85 um 18:12:39Z, Health grün 18:12:44Z; danach `aufgabe:` für den cloud-api-Signierschlüssel 403 `scope_reserved`.

**Grenzen:** `/kg/search` beachtet keine Bindungen. Anhänge über Instanzgrenzen gehen nur über die Brücke (Projekt 37, Stufe B).

### Verschlüsselte Bytes nicht im Auftrag (#4515)

**Zweck:** Ein Dienstschlüssel mit `X-On-Behalf-Of` handelt als die Person. Er darf für sie verschlüsselt hochladen, ihre verschlüsselten Bytes bekommt er aber nicht: `GET`/`HEAD /storage/media/{id}` liefert 403 `encrypted_on_behalf_denied`. Die Person liest mit ihrem eigenen Schlüssel oder über einen signierten Link. cloud-api fällt bei 403 von selbst auf den signierten Link zurück. Es gibt keine Konfiguration und keinen Schalter.

**Prüfen:** `tests/test_encrypted_on_behalf_4515.py` (am Stand davor rot: 200 bzw. 206).

**Rückweg:** Release zurück, ohne Migration. Danach liest jeder `is_service`-Schlüssel über `X-On-Behalf-Of` wieder die verschlüsselten Bytes der Person.

Zuletzt geprobt: 01.12.2026 auf arkserver. Zurück auf a6b2f85 um 01:30:30Z, Health grün 01:30:35Z; wieder vor auf dfef76e um 01:30:35Z, Health grün 01:30:40Z. Kein Traceback im Journal.

## Arbeitskopien für die KI-Prüfung (#4522)

**Zweck:** Vor der Sicherheits- oder Bildprüfung legt storage-api eine verkleinerte Kopie an. Der Worker schickt deren Pfad an die api-ai.
- Bilder: `<AI_SCRATCH_DIR>/ai_images_<id>/image.jpg`.
- Video-Einzelbilder: `ai_thumbs_<id>`.
- Vorgabe für `AI_SCRATCH_DIR` ist `/var/lib/storage-api/tmp-ai`. Am Kern ist es `/var/lib/storage-api-ai`, gesetzt per Drop-in `60-ai-scratch-3692.conf` in storage-api, storage-safety-worker und storage-ai-worker.

**Abhängigkeit:** Die api-ai der Instanz muss diesen Ordner in `VISION_LOKALE_WURZELN` führen. Sonst endet jede Prüfung mit 422 `path_outside_allowed_roots` (oneal, #4439).

**Aufräumen:**
- Nach Erfolg löscht der Worker die Kopie.
- Nach endgültigem Fehlschlag bleibt sie liegen, mit Absicht: für Retries und zum Nachsehen.
- Kann der Worker eine Kopie nicht löschen, schreibt er seit #4522 eine Warnung `Failed to cleanup scratch dir …` ins Log. Typischer Grund: Der Ordner gehört einem anderen Benutzer und ist nicht gruppenschreibbar.

**Wer von Hand nachreiht** (Skript als `storageapi`), setzt `umask 002`. Mit 022 entstehen Ordner mit 2755, die der Worker (`storageworker`) nicht löschen darf. So blieben am 22.11. 321 Kopien liegen.

**Prüfen:** `find <AI_SCRATCH_DIR> -maxdepth 1 -name 'ai_*' -mmin +60` sollte nur Objekte mit `ai_safety_status=failed` liefern.

**Rückweg:** Commit zurücknehmen. Dann wird nur die Warnung wieder still, am Verhalten ändert sich nichts. Die Worker laufen aus demselben Baum. Bis #4523 hat das Deploy-Skript sie nicht neu gestartet, deshalb liefen sie bei diesem Rückweg-Test noch von Hand mit. Zuletzt geprobt: 01.12.2026 auf arkserver. Zurück auf dfef76e um 06:27:06Z, Health grün um 06:27:11Z. Wieder vor auf d354482 um 06:27:11Z, Health grün um 06:27:16Z. Die Worker waren beide Male aktiv.

## Auf eine Sicherheitsprüfung warten nur prüfbare Dateien (#6777)

**Zweck:** Steht eine öffentliche Datei auf `ai_safety_status=pending`, bekommt sie anonym niemand (451 `safety_pending`), bis die Prüfung fertig ist. Für 3D-Dateien, PDF, Office-Dateien und Archive gibt es keine solche Prüfung. Bis #6777 bekamen sie den Vermerk trotzdem, beim Veröffentlichen (`PATCH`), beim Ersetzen des Inhalts (`PUT /storage/files/{id}`) und, außer 3D, beim Upload mit KI-Prüfung. Sie blieben dann für immer gesperrt.

- **Regel:** `storage/medientyp.py` führt eine Liste bekannter Arten ohne Prüfung (3D, PDF, Office, Archive, Schriften, `application/octet-stream`). Nur sie bekommen kein `pending`. Alles andere wartet, auch jede unbekannte Art.
- **Medientyp:** Verglichen wird überall der Typ ohne Parameter, ohne Leerzeichen und klein geschrieben. `application/xhtml+xml; charset=utf-8` gilt als aktives Dokument (Befund M1, #6799). Das gilt auch für die Missbrauchsprüfung und die Ausnahme für Markup.
- **Unverändert streng:** Bilder, Videos, Ton, Text und aktive Dokumente (HTML, XHTML, JavaScript) warten weiter, auch unter einem irreführenden Dateinamen. `requires_safety_verdict` sperrt weiter ohne Urteil, ein Urteil `unsafe` ebenso. Die Missbrauchsprüfung (#3329) für Bilder und Videos ist nicht berührt.
- **Bestand:** Alte Vermerke räumt der Code nicht von selbst weg. Wer eine solche Datei neu veröffentlicht, löst den Vermerk dabei.
- **Prüfen:** `tests/test_safety_pending_6777.py`.
- **Rückweg:** voriger Commit, keine Migration.

## Ausrollen am Kern: Worker laufen mit (#4523)

**Zweck:** `.devops/scripts/deploy-arkserver.sh` startet nach dem API-Neustart und dem Health-Check alle Worker neu, die denselben Code ausführen. Gemeint sind alle **aktiven** systemd-Service-Units, deren `WorkingDirectory` das Live-Verzeichnis ist, ohne die API. Am 01.12.2026 waren das `storage-safety-worker`, `storage-ai-worker`, `celery-worker` und `storage-embeddings-worker`. Die Liste ermittelt das Skript bei jedem Lauf selbst, eine feste Liste gibt es nicht. Sie steht im Plan, auch bei `--dry-run`. Inaktive Units wie `celery-beat` und `flower` bleiben aus.

**Prüfen:** Ein Worker gilt als oben, wenn er nach `DEPLOY_WORKER_SETTLE` Sekunden (Vorgabe 5) `active` ist und seine MainPID behalten hat. Sonst geht das Skript zurück: Dateien und Marker zurück, API und Worker neu gestartet, beide geprüft. Der Selbsttest `.devops/tests/test-deploy-arkserver.sh` deckt das mit den Fällen M, N und O ab.

**Grenze:** Celery fährt bei SIGTERM warm herunter, höchstens bis zum `TimeoutStopSec` der Unit (1–2 min). Eine Aufgabe, die dann noch läuft, etwa ein langer Transcode, wird abgebrochen und neu zugestellt (`task_acks_late`, `task_reject_on_worker_lost`). Sie beginnt also von vorn.

**Rückweg:** Das Skript ist Werkzeug und liegt nicht im Live-Verzeichnis. Zurück heißt: den Commit zurücknehmen. Am laufenden Dienst ändert sich dadurch nichts.

## Ausrollen am Kern: neue Abhängigkeiten (#5641)

**Zweck:** `requirements.txt` in LIVE weicht absichtlich vom Repo ab: Die Zeile für mac-transcoding-api ist dort der lokale Pfad `/var/code/mac-transcoding-api`. Bis #5641 brach das Deploy-Skript deshalb bei jeder Änderung an der Datei ab. Jetzt führt es eine Änderung zusammen, wenn sie nur Zeilen **hinzufügt** und jede neue Anforderung im LIVE-venv **schon installiert** ist (geprüft mit `packaging` gegen `importlib.metadata`). Die neue Datei ist die des Ziels, mit den Abweichungen von LIVE Zeile für Zeile übernommen. Sie wird gesichert und beim Rückweg zurückgeschrieben wie jede kopierte Datei.

**Das Skript installiert nichts.** Fehlt ein Paket oder passt die Version nicht, bricht es vor jeder Änderung ab und nennt das Paket. Dann zuerst von Hand ins LIVE-venv installieren (`/var/www/api-storage.arkturian.com/venv/bin/pip install '<anforderung>'`), danach erneut ausrollen. Entfernte oder geänderte Zeilen, URL-Anforderungen und eine Abweichung, die sich nicht Zeile für Zeile übertragen lässt, bleiben Handarbeit (Abbruch).

**Prüfen:** Selbsttest `.devops/tests/test-deploy-arkserver.sh`, Fälle P (hinzugefügt und installiert), Q (nicht installiert) und R (Zeile entfernt).

**`cryptography`:** steht seit #5641 ausdrücklich in `requirements.txt`. `main` importiert `storage.encryption` beim Start. Vorher kam das Paket nur über google-auth, und mit google-auth 2.45 fehlte es in einem frischen venv (aiserver, 08.12.2026).

**Rückweg:** Commit zurücknehmen. Das Skript bricht dann bei `requirements.txt` wieder ab; die zusätzliche Zeile in LIVE stört nicht.

**Privates Paket in eigener Datei (#7418):** mac-transcoding-api steht seit #7418 nicht mehr in `requirements.txt`, sondern in `requirements-transcoding.txt` (beide Zeilen wörtlich verschoben). Damit bauen studio-test, die CI und die Kundeninstanzen ihre venv aus `requirements.txt` ohne Zugang zum privaten Repo. Nur der Kern und oneal installieren die zweite Datei.
- **Ausrollen am Kern:** `merge_requirements` lässt eine aus `requirements.txt` entfernte Zeile genau dann zu, wenn sie wörtlich in `requirements-transcoding.txt` des Ziels steht und eine `git+`-Zeile, ein Kommentar oder leer ist. Eine gewöhnliche Paketzeile darf so nicht verschwinden. Ihre LIVE-Entsprechung (der lokale Pfad) verlässt `requirements.txt` mit ihr. Jede andere Entfernung bricht weiter ab. `requirements-transcoding.txt` geht wie jede Datei nach LIVE. Installiert wird nichts, das Paket bleibt in der venv.
- **`deploy.yml` (nur von Hand):** schreibt die Zeile in `requirements-transcoding.txt` auf den lokalen Pfad um und installiert beide Dateien.
- **oneal:** `wechsel.sh` setzt den lokalen Pfad in der Datei, die die Zeile im Ziel trägt (vor #7418 `requirements.txt`, danach `requirements-transcoding.txt`).
- **Rückweg:** voriger Commit. Das Zurück-Ausrollen fügt die `git+`-Zeile wieder in `requirements.txt` ein. Das bricht ab, weil sie auf eine URL zeigt. Darum zurück über die Sicherung des Releases und nicht über ein neues Release: `requirements.txt` aus der Sicherung zurück und `requirements-transcoding.txt` in LIVE löschen. Sie war vorher nicht da, und bleibt sie liegen, bricht das Wieder-vor an der Drift-Prüfung ab („exists but is new in this release“). Live am Kern bcaa44c seit 18.12.2026 12:10Z (Bericht: „2 line(s) moved to requirements-transcoding.txt“, LIVE `requirements.txt` gleich dem Repo, `import transcoding` geht). Zuletzt geprobt am 18.12.2026 am Kern: `requirements-transcoding.txt` gelöscht und `requirements.txt` aus der Sicherung zurück auf 4b9f371 um 12:10:47Z, Health grün um 12:10:52Z; wieder vor auf bcaa44c um 12:10:58Z, Health grün um 12:11:06Z. Alle Arbeiter beide Male aktiv.
- **Altskripte** `setup-server.sh` und `deploy-to-server.sh` installieren `requirements-transcoding.txt` zusätzlich, wenn es sie gibt.

**Paket nur für Linux (#7418):** `pysqlite3-binary` gibt es nicht für macOS. Die Zeile trägt deshalb `; sys_platform == "linux"`, sonst baut studio-test auf studio keine venv. Auf dem Kern, auf oneal und bei den Kundeninstanzen ändert das nichts; der Kundenlauf entfernt die Zeile auf arm64 weiter selbst.
- **Ausrollen am Kern:** `merge_requirements` lässt eine geänderte Zeile genau dann zu, wenn Paket, Extras und Versionsgrenze gleich bleiben, nur eine Plattform-Angabe dazukommt, sie im LIVE-venv zutrifft, das Paket dort passt und LIVE an dieser Zeile nicht abweicht. Jede andere Änderung bricht weiter ab. Selbsttest: Fälle W (erlaubt), X (trifft hier nicht zu), Y (andere Version) und Z (LIVE weicht ab).
- **Rückweg:** Das Zurück-Ausrollen nimmt die Angabe wieder weg und bricht daran ab. Darum `requirements.txt` aus der Sicherung des Releases zurücklegen. Zuletzt geprobt am 19.12.2026 am Kern: zurück auf 2a5162c um 08:43:16Z, Health grün um 08:43:21Z; wieder vor auf a3fdc4b um 08:43:26Z, Health grün um 08:43:32Z. Alle Arbeiter beide Male aktiv.
- **Tests auf studio:** Dort läuft ffmpeg 9, am Kern ffmpeg 5. Tests, die ein Video mit Farbangaben erzeugen, kennzeichnen die Bilder mit `setparams`, weil ffmpeg 9 die Ausgabe-Optionen für Primärfarben und Kennlinie nicht mehr übernimmt. Die Tests zu Drive-Sichten und Webseiten-Bereichen (`test_drive_kennung_6443`, `test_webseiten_6443`, `test_metadaten_6443`, `test_opencloud_reference`) brauchen Dateimerkmale (xattr), die Python nur unter Linux kennt. studio überspringt sie. Wer daran etwas ändert, rechnet sie mit `studio-test --local`; vor einem Release laufen sie immer so.

## Dateien an Ort und Stelle (Referenzen, #4561)

**Zweck:** Eine Datei auf der Maschine der Instanz wird im Storage registriert (ID, Metadaten, Suche, `/storage/media/<id>`), **ohne Kopie**. Sie bleibt im Ordner, im Finder auffindbar. Die Rechte und die Signierung sind dieselben wie bei kopierten Dateien.

**Abhängigkeiten:**
- Die Datei muss für den Dienstbenutzer der storage-api lesbar sein, auf P3 zum Beispiel über virtiofs, nur lesend.
- OpenCloud-Ordner (#2810) registriert und prüft der Abgleich in `storage/opencloud.py`; gelesen werden sie auf demselben Weg wie hier.

**Konfiguration** (dienstlokal, ohne Vorgabe im Code):

| Wert | Quelle | Bedeutung |
|---|---|---|
| `STORAGE_REFERENCE_ROOTS` | am Kern: Drop-in `storage-api.service.d/70-reference-roots-4561.conf` (Spiegel unter `systemd/`) | Wurzeln für echte Admins, durch `:` getrennt |
| `STORAGE_REFERENCE_TENANT_ROOTS` | Kundeninstanz: Kundenlauf aus `~/agentos-tenants/<instanz>/storage-referenzen.yaml` (`referenz_wurzeln: {<mandant>: [<pfad>, …]}`, am Steuerrechner, Cloud-release), nur solange die Funktion `storage_referenzen` in der Config-API für die Instanz `an` ist | Wurzeln je Mandantenschlüssel, `mandant=/pfad;mandant=/pfad2` |
| `STORAGE_REFERENCE_ROOTS_DIR` | am Kern: dasselbe Drop-in, `/etc/storage-api/referenz-wurzeln.d` (storageapi:storageapi 0755) | Wurzeln je Mandant zur Laufzeit: eine Datei je Mandant, ein Pfad je Zeile, bei jedem Zugriff gelesen. Eine Datei, die Gruppe oder andere schreiben dürfen, wird verworfen. Leer heißt aus. |
| `STORAGE_REFERENCE_ROOT_PARENTS` | am Kern: dasselbe Drop-in, `/srv/opencloud-views` | Nur darunter nimmt der Onboarding-Aufruf eine Wurzel an, durch `:` getrennt |
| `STORAGE_REFERENCE_VIEW_OWNERS_DIR` | am Kern: dasselbe Drop-in, `/etc/opencloud-views.d` (root:root 0755, schreibt FileSyncs Onboarding I11) | Zuordnung Sicht → Mandant, `<binding>.json` = `{"mandant", "space_id", "sicht"}`, wahlweise `art` (#6443) und `zweck` (#6762); nur Dateien von root, für Gruppe und andere nicht schreibbar |

- **Leer oder nicht gesetzt heißt aus:** Registrieren ergibt 403 `reference_forbidden`.
- **Drive-Bereiche eines Kunden (Projekt 67, seit 11.12.2026):** Die Wurzel ist FileSyncs schreibgeschützte bindfs-Sicht eines eigenen Projekt-Space, `<mandant>=/srv/opencloud-views/<binding>`, zum Beispiel `user-2a7bf30361d8=/srv/opencloud-views/mario-homepage`. Ein persönliches Laufwerk wird nie eingebunden.
  - Die Sicht braucht `mirror=www-data:storageapi:storageworker`. storage-api liefert aus, der HLS-Task liest als `storageworker`.
  - Sie darf **nicht** `xattr-none` tragen: OpenCloud-Objekte erkennt storage-api an `user.oc.id`. Ohne die Kennung antworteten die Pilotobjekte am 11.12. mit 404 `file_missing` (seit #6443: 410 `reference_missing`).
  - Private Konten mit Verschlüsselungspflicht bekommen keine Referenzen (422 `privat_konto_unverschluesselt`). Einzige Ausnahme sind Videos aus „Webseiten-Medien“, siehe „Private Konten“.
  - Ein persönliches OpenCloud-Laufwerk (`…/storage/users/users`) ist nie eine Wurzel. Der Code verwirft es aus jeder Quelle, auch aus env (Projekt 67 / I7).
- **Hinter dem MCP-Gateway** zählt der Mandant des Aufrufers (`X-Caller-Tenant`, geglaubt nur vom Gateway- bzw. Hauptschlüssel), nie der Schlüssel des Gateways selbst. Ein Agent bekommt also nie die Admin-Wurzeln. Beim Lesen gelten zusätzlich die Wurzeln des `origin_tenant` des Objekts.
- Bis 01.12.2026 standen die Pfade des Kerns als Vorgabe im Code. Das galt auf jeder Instanz, auch auf Kundeninstanzen.
- Die Pfade sind Projektdaten des Kunden. Sie gehören nie in die Config-API und nie in `tenants.json`.

**Einrichten:**
1. Wurzel in `~/agentos-tenants/<instanz>/storage-referenzen.yaml` eintragen (Cloud-release, je Ablage eine Zeile) und die Funktion in der Config-API einschalten (Config).
2. Kundenlauf fahren.
3. Registrieren per MCP `assets_register_reference(path=…)` (Vorgabe privat, ohne KI) oder REST `POST /storage/upload` mit `storage_mode=reference` und `reference_path`, ohne Datei.

**Verhalten:**
- Beim Registrieren speichert der Dienst sha256, mtime und Größe.
- Bei jedem Lesen vergleicht er mit einem `stat`:
  - **geändert:** neue Checksumme, Vorschaubilder verworfen, `reference_changed_at` gesetzt;
  - **fehlt:** 410 `reference_missing`, das Objekt bleibt;
  - **Wurzel fehlt oder ist leer** (nicht eingehängt): 503 `reference_root_unavailable`;
  - **nicht lesbar:** 503 `reference_unreadable`.
- `reference_state` (`ok`/`missing`) schreibt nur der Prüflauf. Ein nicht eingehängter Ordner sähe beim Lesen aus wie gelöscht.

**Drive-Dateien an der Kennung (#6443):** Liegt die Datei in einer Sicht unter `OPENCLOUD_VIEWS_ROOT`, merkt sich das Objekt ihre OpenCloud-Kennung (`user.oc.id` → `opencloud_file_id`). Ältere Referenzen bekommen sie beim nächsten Lesen.
- **Umbenannt oder verschoben** in derselben Sicht: Nummer, Link und HLS bleiben, der Pfad wird nachgezogen.
- **Gesucht** wird nur, wenn die Datei nicht mehr am gespeicherten Pfad liegt, und nur in dieser einen Sicht. Ein Durchlauf beantwortet alle Fragen zu der Sicht für mindestens 15 Sekunden, auch die erfolglosen (`storage/drive_kennung.py`). Gemessen am 13.12.2026: 20.000 Dateien in gut 1 s.
- **410 `reference_missing`:** Die Kennung fehlt in einer vollständig gelesenen Sicht. Das gilt auch, wenn die Datei in eine andere Sicht gewandert ist oder unter dem alten Namen eine andere Datei liegt.
- **503:** Die Sicht ist nicht eingehängt oder ein Ordner darin nicht lesbar.
- Als fehlend markiert wird erst nach einem zweiten vollständigen Durchlauf.
- **Der Pfad bleibt intern (#6488):** Ohne Anmeldung, mit dem Schlüssel eines fremden Mandanten und für Agenten anderer Kunden hinter dem Gateway nennen Objektangaben und Listen keinen absoluten `reference_path`, keine Sicht und keinen Ordner aus dem Drive. Relative `reference_path` (Beschriftung aus Abgleich-Skripten) bleiben sichtbar.
- Referenzen außerhalb der Sichten haben keine Kennung und bleiben am Pfad.
- **Rückweg:** voriger Commit, keine Migration. Der alte Code liest am gespeicherten Pfad weiter und antwortet nach einem Umbenennen mit 404 `file_missing`.

**Sicht belegen (#6799 M2):** Liegt eine Referenz in einer Sicht unter `OPENCLOUD_VIEWS_ROOT` und ist `STORAGE_REFERENCE_VIEW_OWNERS_DIR` gesetzt, prüft der Dienst vor jedem Lesen der Quelle, was dort eingehängt ist (`storage/sicht_beleg.py`): nur lesend, der zugeordnete Space (`user.oc.space.id`), derselbe Space wie beim Registrieren, Zuordnung von root für den Mandanten des Objekts. Das gilt für Auslieferung, Vorschaubilder, Transkodieren und Prüfungen.
- Beim Registrieren merkt sich der Dienst den belegten Space am Objekt (`opencloud_space_id`), auch wenn die Datei keine OpenCloud-Kennung hat. Ohne Beleg lehnt er das Registrieren mit 503 ab. Fehlt der Space an einem alten Objekt, wird er nie nachgetragen, das Objekt bleibt bei 503.
- Auch der Abgleich der Webseiten-Bereiche fasst eine Sicht ohne Beleg nicht an.
- Passt etwas nicht: 503 `reference_root_unavailable`. Das Objekt gilt nicht als gelöscht und läuft weiter, sobald die richtige Sicht wieder da ist.
- Ein fertiger HLS-Stream läuft nur weiter, wenn die Sicht bloß nicht eingehängt ist und ihre Zuordnung noch denselben Mandanten und Space nennt. Sonst ist er gesperrt.
- Ohne die Variable (Kundeninstanzen) bleibt es beim bisherigen Verhalten.
- **Rückweg:** voriger Commit. Bestehende Referenzen werden dann wieder ohne diesen Beleg gelesen.

**Onboarding-Aufruf (Projekt 67 / I7, mit I11/I12 abgestimmt):** Ein neuer Kunde bekommt bei FileSync (I11) einen eigenen Drive-Projektbereich und eine schreibgeschützte bindfs-Sicht. FileSyncs Skript gibt `{"mandant", "space_id", "sicht", "geaendert"}` aus. Danach trägt cloud-api (I12) die Sicht hier als Wurzel ein, ohne Neustart und ohne root:

| Aufruf | Wirkung |
|---|---|
| `PUT /storage/referenz-wurzeln/{mandant}` mit Body `{"pfad": "<sicht>"}` | Wurzel hinzufügen, idempotent |
| `GET /storage/referenz-wurzeln/{mandant}` | Wurzeln aus der Datei (`wurzeln`) und alle wirksamen (`wirksam`) |
| `DELETE /storage/referenz-wurzeln/{mandant}?pfad=<sicht>` | Wurzel entfernen, idempotent; Objekte bleiben, ihr Lesen wird abgewiesen |

- **Ausweis:** ein Storage-Schlüssel mit Routenprofil `referenz-wurzeln`, Halter nur cloud-api (FileSync 4b879e5e). Anlegen mit `scripts/service_keys.py`. Alternativ ein echter Admin.
- **Antwort 200:** `{"mandant", "wurzeln": [...], "wirksam": [...], "geaendert": true|false}`, bei GET ohne `geaendert`.
- **Angenommen** wird nur ein eingehängtes Verzeichnis (`ismount`) ohne Symlink, echt unter `STORAGE_REFERENCE_ROOT_PARENTS`, kein persönliches Laufwerk, und nur für den Mandanten aus der root-eigenen Zuordnung der Sicht. Grund (Cloud-worker 0412c801): Am Kern laufen Agenten als derselbe Benutzer wie cloud-api, der Schlüssel ist also in ihrer Reichweite und darf keine Mandantengrenze überschreiten.
- **Fehlercodes:**
  - 401 ohne Schlüssel;
  - 403 `route_profile_denied` (Schlüssel eines anderen Profils), 403 `nicht_berechtigt` (Mandantenschlüssel ohne Profil);
  - 404 `pfad_fehlt` (nicht vorhanden oder kein Verzeichnis);
  - 422 `pfad_ungueltig` (relativ, nicht normalisiert, Symlink), `pfad_ausserhalb`, `keine_sicht` (nicht eingehängt), `persoenliches_laufwerk`, `mandant_ungueltig`;
  - 422 `sicht_fremder_mandant` (die Zuordnung nennt einen anderen Mandanten), `sicht_ohne_zuordnung` (keine, nicht von root, beschreibbar oder für eine andere Sicht);
  - 503 `wurzel_verzeichnis_aus` (Verzeichnis, Eltern oder Zuordnungen auf dieser Instanz nicht eingerichtet).
- **Abbau:** cloud-api ruft zuerst `DELETE`, dann nimmt FileSync die Sicht weg (Tor „Löschen“, I14).
- **Einrichten am Kern (einmal):** `install -d -o storageapi -g storageapi -m 0755 /etc/storage-api/referenz-wurzeln.d`, dazu das Drop-in, dann `daemon-reload` und Neustart.

**Webseiten-Bereiche im Drive (#6443 Teil 2/3):** Was ein Kunde in den Webseiten-Bereich seines Projekts legt, ist zur Veröffentlichung bestimmt. Ein Agent muss dafür nichts tun.
- **Kennzeichen:** In der root-eigenen Zuordnung der Sicht steht `"art": "webseite"`, geschrieben von FileSync (`kundenbereich`). Ohne das Feld bleibt der Bereich privat. Ein anderer Wert zählt als privat und wird gemeldet, ebenso eine Zuordnung, die nicht root gehört, für andere schreibbar ist oder eine andere Sicht nennt. Kein Aufruf und kein Schlüssel macht einen Bereich öffentlich.
- **Abgleich:** `storage-webseiten-sync.timer` (Spiegel unter `systemd/`), alle 5 Minuten, als `storageapi`. Er nutzt den Ordner-Abgleich aus `storage/opencloud.py`, Sammlung `webseite:<sicht>`, Mandant `STORAGE_WEBSEITEN_TENANT` (am Kern `arkturian`, immer der Mandant des Gateway-Schlüssels, sonst findet der Agent des Kunden die Adresse nicht), Herkunft (`origin_tenant`) ist der Mandant der Zuordnung.
  - **Vorhandene Dateien:** öffentlich über die Missbrauchsprüfung, ohne KI. Videos bekommen HLS, unsigniert abspielbar.
  - **Neue Bytes:** werden erneut geprüft.
  - **Scheitert eine Datei** (etwa weil die Warteschlange steht), laufen die übrigen weiter. Der Lauf endet mit Fehler, der nächste holt sie nach. Der Task geht per Namen in die Warteschlange (`transcoding_helper.enqueue_transcoding`), ohne das Paket `tasks` zu laden: Das öffnete die Vektordatenbank, daran brach am 13.12.2026 der erste echte Lauf ab.
  - **Gelöscht und unter gleichem Namen neu angelegt** (neue Kennung): Das alte Objekt übernimmt die Datei, der Link bleibt.
  - **Im Drive gelöscht:** nach zwei vollständigen Durchläufen 410 für alle, der Stream ist gesperrt.
  - **`art` entfernt:** Die Objekte werden beim nächsten Lauf privat. Eine nicht eingehängte Sicht ändert nichts.
- **Ohne Aufnahmeort und Gerät (`storage/metadaten.py`):** Ausgeliefert werden Bilder und Videos ohne GPS, Seriennummern, Besitzername, XMP, Vorschau- und Anhangdaten. Ausrichtung und Farbprofil bleiben. Das Original im Drive bleibt unverändert.
  - JPEG, PNG und WebP ohne neues Kodieren, HEIC, AVIF und TIFF neu geschrieben, Videos neu verpackt (auch GPS-Spuren von Actionkameras fallen weg).
  - Steht nichts davon in der Datei, geht das Original hinaus. Sonst liegt die bereinigte Fassung im Zwischenspeicher des Storage, bei Videos in Originalgröße.
  - Lässt sich eine Datei nicht bereinigen, wird sie nicht veröffentlicht und steht als Fehler im Bericht. Bei der Auslieferung kommt 503 `metadaten_nicht_entfernt`.
  - Nicht abgedeckt: Angaben in Tondateien, PDF, Office, SVG und GIF.
- **Browser:** `Cache-Control: public, max-age=300` statt 3600, damit Gelöschtes auch dort bald verschwindet.
- **Grenze:** Eine Datei, die ein Agent schon vorher selbst registriert hat, bekommt im Webseiten-Bereich ein zweites, öffentliches Objekt. Das selbst registrierte bleibt privat.
- **Rückweg:** voriger Commit. Der alte Code macht keine neuen Dateien öffentlich. Bereiche, die ihr `art` verlieren, stellt er aber auch nicht mehr privat. Deshalb vorher `art` entfernen und einen Lauf abwarten.

**Fotos aus einer vertrauenswürdigen Quelle (#6448, Projekt 72):** Ein Album auf studio (Immich, Lese-Dienst von GoogleFoto) ist die Freigabe für Webseiten. Das Original bleibt auf studio, am Kern liegt nur die Web-Fassung (Bild höchstens 2560 px, Video MP4 bis 1080p).
- **Quelle:** `/etc/storage-api/upstreams.d/<name>.json`, root:root 0644, ausgerollt aus `agentos-betrieb`: `{"basis": "https://<host>", "schluessel": "credential:<name>", "mandant", "besitzer_id"}`. Nur https und nur der Host, kein Pfad. Ausnahme (#6554): Läuft die Quelle am Kern selbst, geht `http://127.0.0.1:<port>` bzw. `http://[::1]:<port>`, nur mit dieser wörtlichen Adresse, kein `localhost`, kein anderer Name, keine andere 127er-Adresse. Grenze: Ist die Quelle aus, kann ein anderer Prozess am Kern ihren Port belegen und bekäme den Bearer; die Missbrauchsprüfung läuft trotzdem. Eine Datei, die nicht root gehört oder für andere schreibbar ist, wird übergangen und gemeldet. Kein Aufruf kann eine Quelle anlegen. `storage_mode=upstream` im Upload ergibt 422 `storage_mode_ungueltig`.
- **Schlüssel:** `/etc/storage-api/upstreams.d/<name>.bearer`, root:root 0600 (Cloud-Operator). Die Unit bekommt ihn per `LoadCredential=`, der Dienstbenutzer liest die Datei nie direkt.
- **Abruf:** eigener Client (`storage/upstreams.py`), nicht `safe_fetch`: nur der konfigurierte Host, feste Pfade, Kennungen nur als UUID, keine Weiterleitung, Größen- und Zeitgrenze. `safe_fetch` und `STORAGE_OUTBOUND_ALLOW_HOSTS` bleiben unverändert, eine freie Adresse auf den Hub bleibt gesperrt.
- **Abgleich:** `storage-upstream-sync.timer` (Spiegel unter `systemd/`), alle 5 Minuten, Benutzer `storageapi`.
  - Neu im Album: Objekt anlegen, öffentlich über die Missbrauchsprüfung, Video zum Transkodieren. Neue Fassung: Datei ersetzen, Vorschauen und HLS neu, erneut geprüft.
  - Aus dem Album: 410 `upstream_entzogen`, Objekt privat, Web-Fassung, Vorschauen und HLS gelöscht. Wieder im Album: dieselbe Nummer.
  - Liste nicht erreichbar, nicht als vollständig markiert oder mit fehlerhaftem Eintrag: nichts ändert sich. Ein einzelner unbrauchbarer Eintrag wird übersprungen.
- **Metadaten:** Bilder werden aus ihren Pixeln neu gebaut (kein EXIF, GPS, XMP, ICC), Videos ohne Metadaten neu verpackt. Nur H.264 bis 1080p wird angenommen. Der Name kommt neutral vom Dienst, sonst `foto-<id>`.
- **studio aus:** Die Web-Fassung liegt am Kern, Seiten laufen weiter. Fehlt sie: 503 `upstream_unavailable` mit `Retry-After: 300`. Ein Entfernen aus dem Album wirkt erst, wenn studio wieder erreichbar ist; sofort wirkt es, wenn man das Objekt im Storage privat stellt.
- **Rückweg:** voriger Commit; die Spalten `upstream_*` sind nur ergänzt. Ohne Code: Timer stoppen oder die `.json` entfernen, dann ruft niemand die Quelle ab, die Objekte bleiben im letzten Stand.
- **Ausgerollt am Kern:** 13.12.2026, a770781 (mit #6443 Teil 1), Timer seit 10:27Z. Rückweg geprobt am 13.12.2026: zurück auf dedb2c7 um 10:26:29Z, Health grün 10:26:39Z; wieder vor auf a770781 um 10:26:44Z, Health grün 10:26:52Z; die vier Worker beide Male aktiv.

**Videos als Referenz (HLS, Projekt 67 / I7):**
- Registriert man ein Video als Referenz, entsteht HLS ohne Kopie des Originals. Die Quelle ist die geprüfte Datei (`references.path_at_read`: Wurzeln, Symlinks aufgelöst). storage-api gibt sie dem Task als `source_path` mit, denn der Celery-Worker hat keine Wurzel-Variablen. Der Task prüft noch einmal (absolut, kein Symlink, reguläre Datei).
- Die Ausgabe liegt immer unter `STORAGE_UPLOAD_DIR/media/<tenant>/<stamm>_transcoded`, nie im Ordner des Originals.
- Die Sicht muss für `storageworker` lesbar sein (bindfs `mirror=…:storageworker`), wenn der Transkodierer im Worker liest. Mit `TRANSCODING_MODE=remote` schickt der Worker die Datei an die transcoding-api.
- **KI:** Die Vorgabe ist `ai_mode=none`, das kostet nichts. Eine Analyse liest dieselbe geprüfte Datei. Für Aufrufer hinter dem Gateway gilt weiter das Recht `storage:ki:analyse` (#4763).
- **Original gelöscht oder aus den Wurzeln heraus:** `/storage/hls-zugang` sperrt den Stream (403), `/storage/media` antwortet mit 410. Umbenennen in einer Drive-Sicht unterbricht nichts (#6443). Eine nicht eingehängte Wurzel und EACCES sperren nicht. Bei 410 registriert man neu.
- **Ausgerollt am Kern:** 11.12.2026, 65c1b5e. Rückweg geprobt am 11.12.2026: zurück auf ded96e6 um 20:03:31Z, Health grün 20:03:36Z; wieder vor auf 65c1b5e um 20:03:41Z, Health grün 20:03:48Z; die vier Worker beide Male aktiv. Das Drop-in mit `STORAGE_REFERENCE_ROOTS_DIR`/`…_PARENTS` bleibt beim Zurückgehen stehen, der alte Code ignoriert es.
- **Original geändert:** Beim nächsten Abspielen gleicht eine Hintergrundaufgabe in storage-api nach der Antwort ab. Bei neuen Bytes gibt es eine neue Checksumme und HLS wird neu eingereiht, ebenso beim Lesen über `/storage/media` und im Prüflauf. Das alte HLS spielt weiter, bis das neue fertig ist. Eine neue KI-Analyse startet dabei nicht.

**Prüfen:**
```bash
set -a; . <env-datei der storage-api>; set +a
sudo -u <dienstbenutzer> -E venv/bin/python scripts/reference_check.py [--tenant p3]
```
- Die Ausgabe hat je auffälligem Objekt eine JSON-Zeile (`changed`, `missing`, `restored`, `skipped`, `unreadable`, `refused`), dazu eine Zeile `summary`.
- Eine Wurzel, die fehlt oder leer ist, wird übersprungen, nichts wird als fehlend markiert.
- Gelöscht wird nie etwas.

**Rückweg:**
- Revert über den Release.
- Das Drop-in am Kern bleibt stehen, auch der alte Code liest dieselben Variablen.
- `reference_changed_at` ist eine nullbare Spalte, der alte Code ignoriert sie.
- Zuletzt geprobt: 01.12.2026 auf arkserver. Zurück auf 8ea25ab um 10:10:00Z, Health 200, Objekt 103963 (Wurzel nicht eingehängt) wie früher 404. Wieder vor auf 7e1acc1 um 10:10:05Z, Health 200, 103963 jetzt 503 `reference_root_unavailable`. Die Worker waren danach aktiv.

**Grenzen:**
- Ohne Datei-ID ist eine verschobene oder umbenannte Datei dasselbe wie eine fehlende. Man registriert sie neu.
- Registrieren liest die Datei einmal ganz, bis `MAX_FILE_SIZE` (500 MB). Das gilt auch für Videos.
- Kundeninstanzen haben keine HLS-Location in nginx (#6125). Dort entsteht HLS, wird aber nicht ausgeliefert.
- Google Docs (native Dokumente) gibt es nicht als PDF. Dafür bräuchte es die Drive-API, die nicht gebaut ist.
- Objekte von vor #4561 haben keine Ausgangswerte. Der erste Lesezugriff übernimmt sie ohne neue Checksumme, außer die Größe weicht ab.

## Private Konten: Uploads nur verschlüsselt (Projekt 39 N1)

**Zweck:** Eine Datei, die einem privaten Konto gehört, legt die storage-api nur verschlüsselt ab, auch wenn der Aufrufer `encrypted=false` schickt. Wege, die nicht verschlüsselt werden können, lehnt sie ab. Ob ein Konto privat ist, weiß nur die auth-api (I3, `GET /api/v1/auth/users/privat`).

**Wem gehört ein Upload:** nur geprüfte Quellen:
- die Person aus `X-On-Behalf-Of` (nur Dienstschlüssel);
- `owner_email`;
- die Agenten- und Personen-Scopes in `grant_scope` (`cloud-session:<Agent>`, `cloud-session-x:<hex>`, `cloud-user:<storage users.id>`).

Ein einziger privater Inhaber macht den ganzen Upload privat.

**Verhalten:**

| Weg | privates Konto |
|---|---|
| `POST /storage/upload`, `POST /storage/upload-ticket` (+ `PUT`), `POST /storage/upload-chunk` | wird verschlüsselt abgelegt |
| `PUT /storage/upload-stream` (bis 2 GiB) | wird beim Eintreffen verschlüsselt: Schlüssel vor dem ersten Byte, auf die Platte kommt nur Geheimtext (`media-enc/<mandant>/.<key>.part`, dann umbenannt). Den Status fragt sie vor dem Lesen des Körpers. |
| `/upload` mit `storage_mode` reference/external, HLS-Ergebnis, `owner_email` oder ohne Bytes | 422 `privat_konto_unverschluesselt`, außer Videos aus „Webseiten-Medien“ (unten) |
| `POST /storage/fetch` | 422 `privat_konto_unverschluesselt` |
| `PUT /storage/files/{id}`, `POST /storage/objects/{id}/replace-image` auf ein unverschlüsseltes Objekt | 422 `privat_konto_unverschluesselt` |
| Status nicht feststellbar (auth-api nicht erreichbar, Fehler, 404, Scope nicht auflösbar, keine Dienstidentität) | 503 `privat_status_unbekannt`, nichts wird gespeichert |

Gemerkt wird nur die Antwort „privat“, 60 s je Konto und Prozess. „Nicht privat“ fragt die storage-api vor jedem Upload neu (#4868): Wird ein Konto privat, verschlüsselt schon der nächste Upload, in jedem Prozess. Ein gemerktes „privat“ verschlüsselt nach dem Umschalten auf offen höchstens 60 s zu oft; das ist die sichere Richtung. „Unbekannt“ wird nicht gemerkt. Ein Upload ohne Inhaber fragt nicht nach. Folge: Je Upload eines offenen Kontos mit Inhaber geht eine Abfrage an die auth-api (I3).

**Ausnahme: Videos aus „Webseiten-Medien“ (Projekt 67 / N4, #6762, freigegeben von Alex):** Wählt ein Kunde im Kundenstart „Drive“ und „Veröffentlichen“, entsteht ein eigener Drive-Bereich für Webseiten-Medien. Ein Video daraus darf ein Agent seines privaten Kontos als Referenz registrieren. Stream und Vorschaubilder liegen dann unverschlüsselt im Speicher. Das Objekt bleibt privat und geht nur signiert hinaus.
- **Kennzeichen:** `"zweck": "webseiten-medien"` in der root-eigenen Zuordnung der Sicht (`STORAGE_REFERENCE_VIEW_OWNERS_DIR`). Das schreibt nur FileSyncs `kundenbereich anlegen --zweck webseiten-medien`, und nur für einen neuen Bereich. Fehlt es oder steht etwas anderes darin, bleibt es beim 422. `art: webseite` genügt nicht.
- **Erlaubt** ist nur `storage_mode=reference` mit `reference_path`, ohne Bytes, `private=true`, nicht öffentlich, ohne Stufe, `ai_mode=none`, ohne `analyze`, `ai_tasks`, `transcribe_audio`, `owner_email`, `external_uri` und HLS-Ergebnis.
- **Der Pfad** muss ohne Symlink und ohne Umweg auf eine Datei in der eingehängten Sicht zeigen. Eingehängt sein muss wirklich der Space aus der Zuordnung (`user.oc.space.id` der Sicht = Teil nach `$` in `space_id`), und zwar nur lesend (`statvfs`, `ST_RDONLY`). Geprüft wird das bei jedem Registrieren und bei jedem späteren Lesen der Quelle (unten). Der Mandant der Zuordnung muss der geprüfte Mandant des Aufrufers sein (`X-Caller-Tenant`). Danach gilt die Wurzelprüfung wie sonst.
- **Grenze:** Ein Video erkennt die storage-api hier an der Dateiendung.
- **Code und Test:** `storage/webseiten_medien.py`, `tests/test_webseiten_medien_7281_n4.py`.
- **Rückweg:** voriger Commit, keine Migration. Schon registrierte Videos bleiben lesbar, neue werden wieder abgelehnt. Zuletzt geprobt: 15.12.2026 auf arkserver. Zurück auf 90196f1 um 11:16:23Z, Health grün um 11:16:30Z; wieder vor auf ab3a116 um 11:16:37Z, Health grün um 11:16:45Z. Die Worker waren beide Male aktiv.

**Ersetzen bei Dienstkonten (#6788):** Gehört die Datei einem Konto `…@api` (z. B. `system@api` hinter dem MCP-Gateway), ist der Besitzer kein Mensch, und die auth-api kennt ihn nicht. Dann zählen die Bindungen der Datei (`media_grants`): Nennt eine davon einen privaten Agenten oder Menschen, bleibt es bei 422. Nennt keine ein Konto, geht das Ersetzen ohne Nachfrage, wie ein Upload ohne Inhaber. Lässt sich eine nicht auflösen, etwa bei einem gelöschten Agenten, bleibt es bei 503. Bindungen, die nur freigeben (`share…`), zählen nicht. Bis #6788 antwortete jedes Ersetzen einer solchen Datei mit 503. Bei menschlichen Besitzern ist nichts geändert. Grenze: Alte Konten `…@system` gelten weiter als unbekannt (503). Test: `tests/test_privat_ersetzen_6788.py`. Rückweg: voriger Commit, keine Migration.

Beim Stream hält die storage-api höchstens ein Segment (64 KiB) Klartext im Speicher. Ein Segment wird erst verschlüsselt, wenn das nächste Byte da ist; so trägt nur das wirklich letzte die Ende-Marke. Eine abgebrochene Übertragung ergibt deshalb nie eine gültige Datei. Die Prüfsumme `X-Content-SHA256` gilt weiter für den Klartext, die gespeicherte `checksum` ist die des Geheimtexts.

**Konfiguration:**

| Wert | Quelle |
|---|---|
| Schalter `funktion.private_konten` (`an`/`aus`, Vorgabe `aus`) | Config-API, Schnappschuss `schnappschuss-storage-api.json` in `STORAGE_CONFIG_FAKTEN_DIR` (Vorgabe `/var/lib/storage-api/config-fakten`), den `konten_box.sh` ablegt; neu gelesen bei jeder Änderung der Datei |
| Dienstidentität `STORAGE_API_SERVICE_CLIENT_ID`, `STORAGE_API_SERVICE_CLIENT_SECRET`, `STORAGE_API_SERVICE_TOKEN_URL` | `/etc/storage-api/ai-client.env` (EnvironmentFile, root 0600). Recht `users:read-privat` bei AuthAPI. Die auth-api-Adresse ist der Ursprung der Token-URL. |

Nur ein ausdrückliches `aus` schaltet die Prüfung ab. Dann wird auch kein Inhaber aufgelöst: Ein Scope, der kein bekanntes Konto nennt, verhält sich wie vor N1 und ergibt kein 503. Fehlt der Schnappschuss, ist er unlesbar oder fehlt der Wert, wird geprüft. Eine Lücke in der Konfiguration lässt so nie Klartext eines privaten Kontos durch. Ohne Dienstidentität antworten Uploads mit Inhaber dann 503. Das gilt auch für einen leeren Schnappschuss nach einem Bündel-Rückweg der Config-API auf einen Stand vor 01.12.2026 und auf einer frischen Instanz, bevor das erste Bündel liegt. Gewollt ist fail-closed (#4624).

**Prüfen:** `tests/test_privat_6701_n1.py`, `tests/test_privat_upload_6701_n1.py` (REST-Pfad, auth-api nachgestellt), `tests/test_segment_sealer_6701_n1.py` (Stream-Verschlüssler). Die Inventur in `test_privat_upload_6701_n1.py` ordnet jeden POST/PUT/PATCH-Weg der App ein und schlägt bei einem neuen Weg fehl, bis jemand entschieden hat, wie er mit privaten Konten umgeht; jeder Weg, der Bytes eines Objekts schreibt, wird dort als privates Konto über REST gefahren. Am Stand vor N1 (dd97c27) sind die Tests rot; grün bleibt nur „Schalter aus“, das alte Verhalten. Die Stream-Tests sind am Stand ce4e90a rot, bis auf „offenes Konto bleibt Klartext“ und „falsche Prüfsumme hinterlässt nichts“, die das alte Verhalten absichern.

**Prüfen am laufenden Dienst (N2):** `GET /health` meldet `encryption_ready` als bloßes Boolean. `true` heißt: Backend, Key-ID und Wiederherstellungsschlüssel sind gesetzt (`ready()`) **und** die Credential `storage-kms-token` liegt nicht leer vor. Das KMS wird dabei nicht aufgerufen, Werte erscheinen nie. Daraus misst Config `storage_kms: bereit`. Test: `tests/test_health_encryption_ready_6701_n2.py`. Rückweg zuletzt geprobt: 02.12.2026 auf arkserver, zurück auf 5d3da59 um 06:49:20Z, Health grün 06:49:26Z (ohne Feld); wieder vor auf 0ac54bc um 06:49:33Z, Health grün 06:49:53Z mit `encryption_ready: true`. Worker beide Male aktiv.

**Einrichten, Reihenfolge:** Erst muss der Schnappschuss mit `funktion.private_konten` auf jeder Instanz liegen (Config, #4624), dann darf dieser Stand ausgerollt werden. Sonst gilt dort „prüfen“, und ohne Dienstidentität oder ohne I3 in der auth-api antworten alle Ablagen mit Inhaber 503. Auf einer frischen Instanz startet die storage-api im Bootstrap vor auth-api und config-api (Cloud-release, 01.12.); wie der Schnappschuss davor hinkommt, klärt #4624.

**Rückweg:** Release zurück, ohne Migration. Danach gilt wieder der Stand vor N1: Uploads privater Konten liegen im Klartext, wenn der Aufrufer nicht `encrypted=true` setzt. Schneller ohne Release: `funktion.private_konten=aus` über die Config-API. Zuletzt geprobt: 02.12.2026 auf arkserver, Schalter `aus`. Zurück auf 7e1acc1 um 03:30:48Z (die drei neuen Module entfernt, fünf Dateien aus der Release-Sicherung), Health grün um 03:31:07Z. Wieder vor auf 5d3da59 um 03:31:12Z, Health grün um 03:31:16Z. Die Worker waren beide Male aktiv, danach lagen alle acht Dateien byte-gleich zu 5d3da59. Ein Upload eines normalen Kontos lag vor und nach dem Rückweg im Klartext (`encrypted: false`, Prüfsumme der Datei auf der Platte gleich der des Originals). Schalter-Rückweg mit Config (N2) am 02.12.2026 auf arkserver, ohne Release und ohne Neustart: `an` seit Bündel 20261202085742 (Kopie 08:57:50Z, Health grün 08:57:58Z); zurück auf `aus` mit Bündel 20261202080420 um 09:10:41Z, Health grün 09:10:44Z; wieder `an` mit Bündel 20261202091120 um 09:11:29Z, Health grün 09:11:30Z. Uploads normaler Konten vor und nach dem Rückweg im Klartext, Prüfsumme auf der Platte gleich. Im Journal 0 × `privat_status_unbekannt`, Traceback oder 5xx.

**Grenzen:**
- Bestehende unverschlüsselte Objekte eines Kontos, das privat wird, bleiben unverschlüsselt. Nur ihre Bytes zu ersetzen wird abgelehnt.
- Hat der Aufrufer den Dateinamen schon in der URL geschickt (`filename=`), wird er bei erzwungener Verschlüsselung übernommen. Ablehnen nähme ihn nicht mehr aus dem Zugriffsprotokoll.
- Ein Upload mit `visibility_level` für ein privates Konto antwortet 422 `visibility_conflict`.
- Interne Ablagen ohne REST-Aufrufer fragen nicht nach: der OpenCloud-Abgleich (`storage/opencloud.py`, kopiert Dateien, die auf der Instanz ohnehin im Klartext liegen), Bilder aus dem Wissensgraphen (`knowledge_graph/pipeline.py`, externe Quelle) und die Tonspur aus einem Video (`storage/service.py`, abgeleitet aus einem bestehenden unverschlüsselten Objekt). Aus verschlüsselten Objekten wird nie etwas abgeleitet.

## Offene Kopie eines eigenen Bildes (Projekt 39 I32)

**Zweck:** Eine Inhaberin eines privaten Kontos gibt bewusst ein eigenes verschlüsseltes Bild als offene Kopie frei, damit sie es in einem Beitrag zeigen kann (`media_bind`, I13b). Das ist der einzige Weg, auf dem Klartext eines privaten Kontos entsteht. Ein Agent kann ihn nicht auslösen.

**Schnittstelle:** `POST /storage/objects/{id}/klartext-kopie`
- `X-API-KEY`: Schlüssel mit `may_assert_mensch` (nur der Portal-Schlüssel der cloud-api);
- `X-On-Behalf-Of: <Inhaberin>`;
- `X-Mensch-Direkt: 1`.

Antwort 201 `{id, kopie_von, encrypted: false, created: true}`. Gibt es die Kopie schon, kommt 200 mit `created: false`.

**Die storage-api prüft:**
- Flag, Kopf und Person zusammen, sonst 403 `mensch_direkt_noetig`;
- die Person ist Eigentümerin, sonst 404;
- das Objekt ist verschlüsselt, sonst 409 `nicht_verschluesselt`;
- es ist ein Bild, sonst 415 `nur_bilder`.

**Die Kopie** ist ein neues, privates, unverschlüsseltes Objekt der Inhaberin: `private_media`, nicht öffentlich, ohne KI-Analyse, `context` `klartext-kopie:<id>`, Vermerk `kopie_von`, `kopie_am`, `kopie_durch`. Dazu ein Eintrag im Entschlüsselungsprotokoll (`via` `klartext-kopie`) und das Ereignis `encrypted_plain_copy`. Das Original bleibt verschlüsselt.

**Abhängigkeit:** Die cloud-api setzt `X-Mensch-Direkt` nur auf dem Portal-Weg der angemeldeten Inhaberin selbst und verwirft den Kopf eingehend; Agentenwege setzen ihn nie (Cloud-worker). Das kann die storage-api nicht selbst unterscheiden.

**Konfiguration:** Spalte `tenant_api_keys.may_assert_mensch` (nullbar, Nachzug in `database.py`), gesetzt nur durch den Betreiber am Portal-Schlüssel der cloud-api.

**Prüfen:** `tests/test_klartext_kopie_6701_i32.py` (REST, Test-KMS). Die Inventur in `test_privat_upload_6701_n1.py` führt den Weg als eigene Klasse `BYTES_PLAIN_BY_OWNER`.

**Mandant (#4870):** Entschlüsselt und abgelegt wird unter dem Mandanten des Objekts. Trägt ein Objekt keinen (Altbestand, die Spalte ist nullbar), gibt es keine Kopie: 409 `mandant_unbekannt`, nichts wird entschlüsselt. Am Kern hatte am 03.12. kein Objekt einen leeren Mandanten.

**Rückweg:** Release zurück. Die Spalte bleibt und schadet dem alten Stand nicht. Schon erstellte Kopien bleiben Objekte der Inhaberin.

## KI-Analyse über das Gateway nur mit Recht (#4763)

**Zweck:** Eine KI-Analyse kostet Geld. Ruft ein Agent oder Mensch über das MCP-Gateway eine Analyse ab, braucht er dafür ein Recht. Vorher konnte jeder mit einem Upload-Werkzeug `ai_mode=vision|full` wählen.

**Regel** (`storage/ki_recht.py`):
- Für eingeschränkte Anfragen mit `X-Grant-Scope-Restrict` (über das Gateway, nicht als Superadmin) gilt: Wer KI anfordert, braucht `X-Caller-Ki-Analyse: 1`. Den Kopf glaubt storage-api nur einem aktiven Schlüssel mit `may_assert_scope` (Gateway-Schlüssel) oder dem Master. Sonst gibt es **403 `ki_analyse_recht_fehlt`**, bevor etwas gespeichert oder eingereiht wird.
- **KI anfordern** heißt:
  - `ai_mode` außer `none` bei `/upload`, `/upload-ticket` (geprüft beim Anlegen des Tickets) und `/upload-chunk`, auch das alte `analyze=true` bei `/upload`;
  - `analyze=true` bei `/fetch`;
  - `/objects/{id}/analyze` und `/analyze-async/{id}`.
- **Frei bleiben:**
  - `none`. `safety` braucht das Recht ebenfalls: Nur bei Bildern ist es eine reine Schutzprüfung, bei Video, Audio und Text läuft die volle Analyse samt Einbettung (Cloud-Security, 02.12.2026);
  - verschlüsselte Uploads, denn sie bekommen nie KI;
  - Anfragen ohne Einschränkung, also Dienstschlüssel für sich selbst, Master und Superadmin.
- **Wann das Gateway den Kopf setzt:** Es setzt ihn, wenn das geprüfte JWT `storage:ki:analyse` trägt oder den ganzen Storage-Server deckt (`mcp:storage:*`, `mcp:*:*`, `mcp:*`, `*`). Das hat AuthAPI am 02.12.2026 festgelegt.

**Konfiguration:** keine. Das Recht `storage:ki:analyse` steht im Katalog der auth-api (Klasse GELD).

**Prüfen:** `tests/test_ki_recht_4763.py`. Am Kern: Ein agent-base-Token über das Gateway mit `ai_mode=vision` ergibt 403, ein developer-Token kommt durch.

**Mitbehoben:**
- `/fetch` reihte ohne `ai_mode` ein, also mit der Vorgabe `full`. Damit lief auch bei `analyze=false` eine bezahlte Analyse, für jeden Aufrufer. Jetzt gilt `none`, außer bei `analyze=true`.
- Der Zweig für Audio-WebM reihte die Analyse auch bei `ai_mode=none` ein.

**Ausgerollt am Kern:** 03.12.2026, 2cd4308 (mit #4754, #4821, #4830), nach dem Gateway mcp-server 6467d08 (06:25:43Z). Rückweg geprobt am 03.12.2026: zurück auf f0a1a6e um 06:34:44Z, Health grün 06:34:49Z; wieder vor auf 2cd4308 um 06:34:55Z, Health grün 06:35:00Z; Worker beide Male aktiv.

**Rückweg:** storage-api auf den Stand vor #4763 zurückstellen; damit ist die Sperre aus. Kopf und Recht schaden ohne die Sperre nicht.

**Grenzen:**
- Einbettung (`/objects/{id}/embed`, `/kg/embed`) ist nicht erfasst.
- Ein Dienst mit eigenem Schlüssel entscheidet weiter selbst über `ai_mode`.

## Uploads eines Menschen über das Gateway (#4969)

**Zweck:** Ein Mensch, der über das MCP-Gateway arbeitet, etwa über den ChatGPT-Connector, hat keinen eigenen Storage-Scope. Sein Upload war bisher an niemanden gebunden: weder er noch der gemeinte Agent kam danach heran (Anlass 138517). Ja von Alex am 03.12. für Stufe 1.

**Wie:**
- Das Gateway schickt `X-Caller-Person` mit der E-Mail aus dem geprüften JWT, nur für Menschen.
- Die storage-api glaubt den Kopf nur einem aktiven Schlüssel mit `may_assert_scope` (dem Gateway) oder dem Master. `may_assert_origin` reicht nicht (`storage/caller_person.py`).
- Bei Upload, Upload-Ticket, Upload in Stücken und `/fetch` bindet sie `cloud-user:<Nummer>` eines **bestehenden** Principals, vor den übrigen `grant_scope` (`_mit_person`).
- Unbekannte Adresse: nichts wird gebunden und **kein Principal angelegt**. Ein Admin-Principal oder `*@api` zählt ebenso nicht.
- Mit `share_with` gibt das Gateway die Scopes der genannten Agenten als `grant_scope` mit. Die Datei landet dann beim Menschen und beim Agenten.
- Ist die Person ein privates Konto, greift wie sonst die Pflicht zur Verschlüsselung (Projekt 39 N1).

**Nicht geändert:** Lesen. Über den Connector bleibt `X-Grant-Scope-Restrict` eingeschränkt, der Mensch sieht dort nicht seine privaten Dateien. Das wäre Stufe 2 und ist nicht freigegeben.

**Prüfen:**
- Upload über den Connector: Die Antwort trägt `grant_scope` mit `cloud-user:<n>`. Im Portal liegt die Datei bei dem Menschen.
- Tests: `tests/test_caller_person_4969.py`.

**Rückweg:** Revert. Neue Uploads sind dann wieder ungebunden. Schon geschriebene Grants bleiben und schaden nicht. Reihenfolge beim Ausrollen: zuerst storage-api (ohne den Kopf ändert sich nichts), dann das Gateway.

## Nichts in fremde Listen legen (Projekt 49, 6924/I5)

**Zweck:** Ein Dienstschlüssel soll beim Hochladen keine Datei in die Liste eines fremden Menschen oder an einen Beitrag legen können (Lückenliste 6931, I3). Lesen ist davon nicht berührt.

**Regeln beim Upload** (`upload`, `upload-ticket`, `upload-chunk`, `fetch`):
- **`cloud-user:<n>`** binden nur:
  - der Mensch selbst (aktueller Principal = n, auch über `X-On-Behalf-Of`);
  - ein Schlüssel mit `may_assert_origin` (Portal der cloud-api);
  - ein Schlüssel mit `may_assert_scope` (Gateway);
  - der Master.
  Alle anderen bekommen 403 `scope_not_allowed`, bevor etwas gespeichert ist (`_check_person_scopes`).
- **`content-post:`** und wie bisher **`chat:`/`aufgabe:`** beim Upload: 403 `scope_reserved`. Gebunden wird nur über den Bindungsschritt `/grants/share`.
- **`/fetch` mit `owner_email`:** dasselbe Tor wie `/upload` (`_may_set_owner_email`), nicht mehr nur `trust_level=admin`.

**Grenze:** `cloud-session:` (Agenten) binden weiter alle Schlüssel. Das Gateway, die cloud-api, YouTube und GoogleFoto brauchen es, und es ist kein Partnerweg.

**Prüfen:** `tests/test_upload_scope_owner_6924_i5.py`.

**Rückweg:** Revert. Keine Daten, keine Migration. Zuletzt geprobt am 04.12.2026 am Kern: zurück auf 606028a um 08:29:27Z (Health grün), wieder vor auf 87944d3 um 08:29:38Z (Health grün), die vier Worker aktiv. Das Skript schreibt den vollen Commit in `.deployed-rev`, sonst meldet `/health` `commit: null`.

## Freigabe-Host aus der Config-API (#4754)

**Zweck:** Die Basis der Freigabe-Adresse (`https://files.<portal_fqdn>`) kommt je Instanz aus der Config-API. Bisher lieferte sie nur die Variable.

**Konfiguration:**
- **Quelle:** Schnappschuss `storage.freigabe_adresse` (`storage/config_fakten.py`, `freigabe_adresse()`).
- **Wann die Config-API ihn liefert:** Sie leitet ihn erst ab, wenn das Merkmal `freigabe_host: bereit` gesetzt ist. Ohne Wert fehlt der Schlüssel, sie schickt nie `""`.
- **Rückfall:** Fehlen der Schlüssel oder der ganze Schnappschuss, gilt `STORAGE_SHARE_BASE_URL` (am Kern in `/etc/storage-api/secrets.env`; kein Geheimnis). Leer heißt aus.
- **Gültige Form:** nur `https://<host>[:port]`, ohne Pfad und ohne `/` am Ende. Jede andere Form gilt als Fehler der Config-API: Sie wird geloggt und schaltet den Freigabe-Host aus, damit kein Link auf einen falschen Host zeigt.
- **Ohne Neustart:** Eine neue Generation wirkt über die mtime.

**Was der Wert steuert:**
- `share_url` (`<basis>/<id>/<name>`, nur bei öffentlichen Objekten);
- die Basis der Freigabe-Links `<basis>/s/<token>` (ohne Wert: `<api-host>/storage/s/<token>`);
- die Form der Weiterleitung, wenn ein Link über den Freigabe-Host geöffnet wird (`_is_share_host`).

Welche Wege der Freigabe-Host ausliefert, legt der nginx-vhost fest, nicht die storage-api.

**Prüfen:**
- Tests: `tests/test_freigabe_adresse_4754.py`.
- Bereitschaft des Hosts: `GET https://files.<portal_fqdn>/s/<erfundener Token>` ergibt 404 `application/json` `{"detail":"Not found"}`.
  - Ein 404 als text/html kommt von nginx und belegt nichts.

**Rückweg:** Revert. Dann gilt allein die Variable.

### Nur mit dem Namen aus `share_url` (#7368)

**Zweck:** Eine öffentliche Datei findet auf dem Freigabe-Host nur, wer den Link bekommen hat. Bis 17.12.2026 hat der vhost den Namen verworfen, und die Nummer allein genügte. Man konnte die Dateien also durchzählen.

**Weg:** Der vhost leitet `/<id>[/<name>]` an `/storage/f/<id>[/<name>]` weiter, nicht mehr an `/storage/media/<id>`. Die Middleware `_ShareHostEntry` (`main.py`) prüft das Objekt und den Namen (`storage/share_names.py`).
- **Passt es,** geht der Aufruf als `/storage/media/<id>` weiter, mit allen Regeln dieses Wegs: Signatur, private Objekte, Range, HEAD, Varianten.
- **Der Freigabename** (`url_builder.share_name`) ist der lesbare Dateiname. Bleibt davon nichts übrig (etwa bei nicht-lateinischen Namen), sind es die ersten 12 Zeichen der Prüfsumme plus Endung (Cloud, 36324). Ohne beides gibt es keine `share_url`.
- **Es passt nur:** der aktuelle Freigabename oder ein früherer. Die nackte Nummer passt nie.
  - Am Kern hatten am 17.12. 31 von 23.948 öffentlichen Dateien keinen lesbaren Namen. Seit 03.12. wurde keine davon über den Freigabe-Host aufgerufen, deshalb gibt es keine Altregel.
- **Sonst:** 404 `{"detail":"Not found"}` mit `no-store`. Das gilt gleich für die nackte Nummer, einen falschen Namen, eine unbekannte, gelöschte oder verschlüsselte Nummer und andere Methoden als GET/HEAD.
- Die Weiterleitung von `/s/<token>` nimmt denselben Freigabenamen.

**Frühere Namen:** Ändert sich der Freigabename über `original_filename` (PATCH, PUT `/files`, Referenz, OpenCloud) oder über die Prüfsumme (neue Bytes), kommt der bisherige nach `metadata_json.freigabe_namen`, höchstens 10. Bei neuen Objekten und leeren Namen gibt es keinen Eintrag.
- Der Schlüssel gehört dem Server. Ein PATCH von `metadata_json` setzt und löscht ihn nicht, auch nicht mit `null`.
- Keine Antwort zeigt ihn (`StorageObjectResponse`, Serialisierer), weil ein alter Dateiname enthalten kann, was eine Umbenennung entfernen sollte (ReviewCodex, 36347).
- Änderungen von vor dem 17.12.2026 kennt der Storage nicht.

**Konfiguration:** keine. Die Reihenfolge zählt:
1. storage-api mit `/storage/f`;
2. danach der vhost: am Kern `/etc/nginx/sites-available/files-arkturian`, auf Kunden `oberflaeche-vhost.sh` (Art `storage-freigabe`) der cloud-api.

Kommt der vhost zuerst, antwortet jeder Link mit 404. Deshalb meldet `/health` das Feld `freigabe_eingang: true`, sobald der Eingang da ist. Der Kundenlauf schreibt den vhost nur dann auf `/storage/f`, sonst bleibt `/storage/media` (Cloud-worker, 0a9d1449).

**Prüfen:**
- Tests: `tests/test_share_entry_7368.py`.
- Von außen: ein echter Link `files.<…>/<id>/<name>` ergibt 200. `files.<…>/<id>` und `files.<…>/<id>/x.png` ergeben 404 `application/json`.

**Grenze:** Ein Freigabe-Link (`/s/<token>`) auf eine Datei ohne Namen und ohne Prüfsumme führt auf dem Freigabe-Host zu 404.

**Rückweg:** Im vhost `proxy_pass …/storage/media/$mid$is_args$args` wieder einsetzen, dann `nginx -t` und reload. Danach den Commit zurücknehmen. Die gemerkten Namen bleiben in `metadata_json` stehen und stören nicht. Zuletzt geprobt: 17.12.2026 am Kern. nginx zurück um 18:27:51Z, storage-api zurück auf 0c49bd9 um 18:28:17Z, Health grün um 18:28:23Z. Wieder vor auf 48fc3e3 um 18:28:29Z, Health grün um 18:28:35Z, nginx vor um 18:28:41Z. Die Worker waren beide Male aktiv.

### Mehrere Namen des Freigabe-Hosts (#4898)

**Zweck:** Ein Kunde bekommt einen Anzeigenamen (etwa `files.agentos.neo-it.net` neben `files.neoit.arkturian.com`). Links, die unter dem alten Namen hinausgegangen sind, sollen weiter gehen.

- **Quelle:** Schnappschuss `storage.freigabe_hosts` (`freigabe_hosts()`), eine Liste von `https://<host>[:port]` mit demselben Muster wie die Adresse. Die Config-API leitet sie aus allen Namen der Oberfläche `storage-freigabe` ab (Zeile `portal`, mit `anzeige_unterdomains: bereit` auch `anzeige`).
- **Wirkung:** Erkannt wird die Liste plus der Host der Adresse. Neue Links nehmen weiter allein `storage.freigabe_adresse`.
- **Ohne Schlüssel:** Es gilt nur die Adresse, wie vorher.
- **Ungültige Liste** (kein Array oder ein Eintrag falsch): Sie wird geloggt, und es gilt nur die Adresse.
- **Kein Rechte-Tor:** Die Erkennung wählt nur die Form der Weiterleitung (`/<id>/<name>` statt `/storage/media/<id>`). Ob ein Link gilt, entscheiden Token und Signatur. Ein falscher Wert kann einen Link brechen, aber keinen öffnen.
  - Warum es ohne Liste bricht: Der files-vhost lässt nur `/s/…` und `/<id>[/<name>]` durch. Ein nicht erkannter Host bekommt `/storage/media/…` und damit 404 von nginx.
- **Reihenfolge beim Umstellen:** erst die Liste mit beiden Hosts, dann die Basis. vhost und Zertifikat für den neuen Namen müssen vorher stehen.
- **Tests:** `tests/test_freigabe_hosts_4898.py`.
- **Rückweg:** Revert. Dann gilt nur noch die Adresse, und alte Links unter einem zweiten Namen gehen nicht mehr.

## CORS-Ursprünge aus der Config-API (#4899)

**Zweck:** Das Portal einer Kundeninstanz ruft die storage-api unter seinem Anzeigenamen fremd-ursprünglich auf (#4897: Die Vorschau eines signierten Links scheiterte ohne `Access-Control-Allow-Origin`).

**Konfiguration:**
- **Quelle:** Schnappschuss `storage.cors_ursprunge` (`storage/config_fakten.py` `cors_ursprunge()`, geprüft in `storage/cors.py`). Es ist eine Liste von `https://<host>`, kleingeschrieben, ohne Pfad und ohne Port. Abgeleitet wird sie aus denselben Fakten wie `portal.ursprunge`: bei Kunden Portal und Anzeigename, am Kern die cloud2-Namen.
- **Mit Schlüssel** entscheidet allein der Schnappschuss.
- **Ohne Schlüssel oder ohne Schnappschuss** gilt `CORS_ORIGINS` aus der Umgebung, wie vorher. Ohne Variable gilt die Vorgabe in `config.py`.
- **Ungültige Einträge** fallen weg und werden geloggt. Ist der Wert keine Liste, ist kein fremder Ursprung erlaubt. Gleicher Ursprung ist davon nie betroffen.
- **Ohne Neustart:** Die Prüfung fragt den Schnappschuss je Anfrage. Neu gelesen wird er nur bei neuer mtime.

**Wo es wirkt:**
- In der CORSMiddleware (`UrsprungsCORSMiddleware`) und im HEAD-Zweig für `/storage/media/{id}` (`_apply_cors_for_head`).
- **Bei Kunden** reicht nginx `/svc/storage/` ohne eigene CORS-Köpfe durch. Dort gilt also diese Liste.
- **Am Kern** spiegelt nginx (`/etc/nginx/sites-enabled/storage-api`) jeden Origin und blendet die Köpfe der storage-api aus. Ausnahme ist `/storage/upload-stream`. Bevor nginx am Kern eng wird, braucht die Liste dort die volle Menge (content, tree …).

**Prüfen:** Signierten Link mit `Origin: https://<anzeige>` holen: Es kommt ACAO mit genau diesem Ursprung und `Vary: Origin`. Ein fremder Ursprung bekommt kein ACAO. Tests: `tests/test_cors_ursprunge_4899.py`.

**Rückweg:** Revert. Dann gilt allein `CORS_ORIGINS`, und der Anzeigename bekommt bei Kunden wieder kein ACAO.

## Wissensgraph prüfen (#4830)

**Prüfen:** `GET /storage/kg/health` mit einem Schlüssel der Instanz.
- **Ohne `OPENAI_API_KEY`:** 200 mit `status: degraded` und `openai_configured: false`. `detail` sagt dann, dass Einbettung und semantische Suche fehlen, Ablage, Auslieferung und Varianten aber gehen. Auf Kundeninstanzen ohne Schlüssel ist das der Normalfall, kein Fehler.
- **Mit Schlüssel:** `status: healthy` mit Modell und Dimensionen.
- **`status: unhealthy` mit `error`:** Die Vektorablage selbst ist nicht erreichbar.

Die Zahlen kommen direkt aus der Vektorablage. Das Modul mit dem OpenAI-Client wird nur mit Schlüssel geladen; vorher scheiterte der Aufruf ohne Schlüssel schon beim Import.

**Rückweg:** Revert.

## Einstufung beim Hochladen: entfernt (#3391, #3413)

Der Schatten, in dem Jev zwischen „privat“ und „personal“ vorschlug, lief vom 19.11. bis 03.12.2026. Am 03.12.2026 wurde er ganz entfernt, Code und Drop-in `einstufung.conf` (Entscheid Cloud d9b2db23). Privat bleibt Vorgabe.

**Auswertung** (Issue #3413, Kommentare 17760, 17769, 17786):
- 404 Uploads, 0 Fehler, 0,0046 $ insgesamt.
- Bei Schwelle 0,8 wären 57 (14 %) für den ganzen Mandanten lesbar geworden.
- Kein Besitzer hat eine Stufe geändert, es gibt also keine echten Etiketten.
- Empfehlung von AiApi und Storage für einen späteren Versuch: Schwelle 0,9 und die feste Regel „ohne Schlagwort, Kontext und Sammlung immer privat“.

Die alten Einträge `metadata_json.einstufung_schatten` an den 404 Objekten bleiben stehen. Sie enthalten nur Vorschlag, Quelle und Zahlen, keine Namen.

**Rückweg:** Revert.

## Abgeleitete Dateien im Cache: nie leer, nie halb (#5290)

Varianten (`format`, `variant`, `width`, Trim), Videobilder, Audio-Umwandlungen, PDF-Vorschauen und optimierte GLBs liegen als abgeleitete Dateien unter `webview/<mandant>/` bzw. im GLB-Cache. Bis 06.12.2026 wurden sie direkt an ihren Platz geschrieben. Ein zweiter Abruf während des Schreibens sah die Datei schon und bekam 200 mit 0 Bytes. Safari behielt diese leere Antwort eine Stunde (`max-age=3600`), und das Portal zeigte eine Dateikarte statt des Bildes.

- **Schreiben:** `storage/cache_files.atomic_target(path)` legt eine Temp-Datei im selben Ordner an, mit Präfix `.tmp-` und derselben Endung, weil ffmpeg und PyMuPDF das Format an der Endung erkennen. Nach dem Erzeugen kommt sie mit `os.replace` an ihren Platz. Bei einem Fehler wird sie entfernt. Ein leeres Ergebnis gilt als Fehler.
- **Lesen:** `cache_files.ready(path)` zählt nur eine Datei mit Inhalt. Eine leere wird gelöscht und neu erzeugt.
- Zwei gleichzeitige Abrufe erzeugen im schlimmsten Fall doppelt. Keiner sieht eine halbe Datei. Eine Sperre gibt es bewusst nicht.
- **Bestand am 06.12.2026:** 69 leere Dateien unter `webview/` und `thumbnails/` am Kern, keine jünger als 01.11. Sie heilen beim nächsten Abruf.
- **Prüfen:** `tests/test_cache_atomic_5290.py` (zweiter Abruf während des Erzeugens, leere Altdatei, Fehler ohne Rest).
- **Rückweg:** Release zurück, keine Daten. Liegen gebliebene `.tmp-*` darf man löschen.

**Nach einem Austausch neu (#6928):** Wird eine Datei an Ort und Stelle ersetzt (`PUT /storage/files/{id}`, `POST /storage/objects/{id}/replace-image`, geänderte Referenz, neue Fassung aus einem Upstream), entfernt `cache_files.drop_derivatives` alle ihre abgeleiteten Dateien. Der nächste Abruf baut sie aus den neuen Bytes. Bis 15.12.2026 räumte `PUT` nichts weg, die Vorschau zeigte das alte Bild.

- Die Namen aller Arten stehen nur in `derivative_prefixes`. Kommt eine neue Art von Ableitung dazu, gehört ihr Name dorthin.
- Lässt sich eine Datei nicht löschen, steht eine Warnung im Log. Sie liefert dann weiter das alte Bild.
- **Grenze:** Baut ein Abruf genau während des Austauschs eine Vorschau aus den alten Bytes und legt sie erst nach dem Aufräumen ab, bleibt sie liegen. `refresh=true` erneuert sie.
- **Rückweg:** voriger Commit, keine Migration.

**Video ohne Stream austauschen (#6934):** `PUT /storage/files/{id}` baut für ein ersetztes Video einen HLS-Stream, auch wenn es vorher keinen hatte. Mit dem Formularfeld `hls=false` bleibt es ohne. Die Sicherheitsprüfung läuft in beiden Fällen, ein öffentliches Video antwortet bis zum Ergebnis mit 451.

- Hat das Objekt schon einen Stream oder entsteht gerade einer, kommt 409 `hls_vorhanden`, und nichts wird geschrieben. Der Stream zeigte sonst weiter den alten Film.
- Verschlüsselte Objekte haben nie einen Stream, das Feld ändert dort nichts.
- **Die Wahl bleibt am Objekt** (#6934 M1, ReviewCodex #7000/37090): `hls=false` setzt `transcoding_status=ohne_stream`. `enqueue_transcoding` reiht ein solches Objekt auf keinem Weg ein: nicht beim Nachholen im Kundenlauf (`hls_nachholen`), nicht bei `PATCH is_public=true`, nicht bei einer geänderten Referenz, OpenCloud oder dem Webseiten-Abgleich. Ein späterer Austausch ohne `hls=false` hebt die Wahl auf und baut den Stream wie sonst. Videos ohne diese Wahl werden weiter nachgeholt.
- **Rückweg:** voriger Commit, keine Migration. Das Feld wird dann ignoriert, und es entsteht wieder ein Stream. Ab dem Stand mit `ohne_stream` (#6934 M1): Der Stand davor nimmt solche Objekte beim Nachholen nicht, ein `PATCH is_public=true` reiht sie dort aber wieder ein. Live am Kern f7ccadf seit 18.12.2026 10:54Z. Zuletzt geprobt am 18.12.2026 am Kern: zurück auf afe1f3b um 10:55:01Z, Health grün um 10:55:07Z; wieder vor auf f7ccadf um 10:55:14Z, Health grün um 10:55:22Z (`storage/routes.py`, `storage/transcoding_helper.py`, `tasks/transcoding.py`). Alle Arbeiter beide Male aktiv.

## Varianten vergrößern nie (#5429)

Eine Größengrenze verkleinert nur: `variant=thumbnail` (320), `medium` und `large` bzw. ohne Angabe (1920), `display_for=figma-feed` (1024) und `width` oder `height` allein. Ein kleineres Bild kommt in seiner Originalgröße zurück, im gewünschten Format. Bis 07.12.2026 wurde es auf die Grenze hochgerechnet, etwa 120×40 auf 1920×640, und erschien im Portal aufgeblasen und unscharf. `width` **und** `height` zusammen sind eine ausdrückliche Zielbox und bleiben wie bisher.

- **Cache:** Der Dateiname einer Variante trägt die Grenze, nicht die wirkliche Größe. Schon erzeugte, vergrößerte Varianten entfernt `scripts/purge_upscaled_variants.py --db … --upload-dir …` (ohne `--apply` wird nur gezählt). Gelöscht werden nur Varianten, deren lange Kante größer ist als die des Originals. Die Maße kommen aus der DB, sonst aus dem Kopf der Quelldatei. Der nächste Abruf baut die Variante neu.
- **Prüfen:** `tests/test_no_upscale_5429.py`.
- **Rückweg:** Release zurück. Der alte Stand vergrößert wieder, Daten gehen nicht verloren. Zuletzt geprobt: 07.12.2026 auf arkserver. Zurück auf c117430 um 19:55:20Z, Health grün um 19:55:25Z; wieder vor auf 49be2d8 um 19:55:30Z, Health grün um 19:55:34Z. Aufräumen am Kern 07.12. 19:56Z: 43.879 Varianten geprüft, 5.447 vergrößerte gelöscht, 28.875 in Ordnung, 4.200 ohne Objekt und 5.357 ohne lesbare Größe unberührt.

## Signierte Links an eine Sitzung binden (Projekt 52, 7038/I3)

Das Portal lädt private Dateien über signierte Links (cloud-api `media-urls` → `POST /storage/sign`, bis 15 min). Die Signatur ist zustandslos. Nach dem Abmelden ging derselbe Link deshalb weiter, bis er ablief.

- **Binden:** `POST /storage/sign` nimmt optional `sitzung` an: eine undurchsichtige Kennung des Signierers, 16–64 Zeichen `[A-Za-z0-9_-]`, sonst 422 `invalid_sitzung`. Der Link trägt dann `&s=<sitzung>`, und die HMAC deckt `id:exp:kid:s`. Weglassen oder Tauschen von `s` macht den Link ungültig (403 `invalid_signature`). Ohne `sitzung` bleibt alles wie bisher.
- **Beenden:** `POST /storage/sign/sitzung-ende {"sitzung": …}` mit einem Schlüssel, der signieren darf (`sign_tenants`), ohne `X-On-Behalf-Of`. Der Aufruf ist idempotent (`neu` false beim zweiten Mal). Auch reine Signierschlüssel (`sign_only`) und die Profile `portal-signer` und `chat-signer` dürfen ihn rufen. Danach gibt jeder Link der Sitzung 403 `sitzung_beendet`, bei GET und HEAD, und `/storage/sign` verweigert die Kennung (403 `sitzung_beendet`).
- **Speicher:** Tabelle `link_sitzung_ende`, nur SHA-256 der Kennung, Zeitpunkt und Signierer. Eine Zeile bleibt 960 s (längste Linklaufzeit plus Uhrtoleranz), danach räumt der nächste Aufruf sie weg. Eine Kennung muss je Anmeldung neu sein.
- **Gegenseite:** Wirksam wird es erst, wenn die cloud-api `sitzung` mitschickt und beim Abmelden im Portal `sitzung-ende` ruft (CloudV2/Cloud, Projekt 52). Die Kennung darf beim Token-Refresh nicht wechseln.
- **Kennung (Entscheidung Cloud, 08.12.2026, für cloud-api #5568 und content-api #5576):** `sitzung = sha256_hex("agentos-dateilink:" + sid)`. `sid` ist die Sitzungskennung aus dem Token der Browser-Sitzung der auth-api. Die rohe `sid` kommt nie in einen Link, denn `s` steht offen in Adresszeile und Zugriffslog. Redigiert werden dort nur `token`, `access_token`, `ticket`, `k` und `sig`.
- **Kopplung an die Token-Laufzeit:** Ein Zugangstoken kann nach dem Abmelden noch neue Links anfordern, bis es abläuft. `/storage/sign` verweigert die beendete Kennung nur, solange die Zeile steht: `HALTEN_S` = 960 s in `storage/link_sitzung.py`. Portal-Tokens leben 900 s. **Wer die Laufzeit der Browser-Tokens verlängert, hebt vorher `HALTEN_S` an.** Sonst ließe sich eine beendete Sitzung danach neu signieren.
- **Back-Channel Logout:** `POST /storage/backchannel_logout`, nach OpenID Connect Back-Channel Logout 1.0, ohne Schlüssel. Die auth-api schickt beim Ende einer Browser-Sitzung `logout_token` als form-POST. Die storage-api beendet dann die abgeleitete `sitzung` wie oben. Das wirkt auch, wenn das Portal beim Abmelden nichts ruft.
  - Geprüft werden: Kopf `alg=RS256` mit `kid`, `typ` leer, `logout+jwt` oder `JWT`; die Signatur gegen die `jwks_uri` aus der Discovery des Ausstellers (dort muss derselbe `issuer` stehen); `iss` gleich; `aud` enthält die eigene client_id; `iat` höchstens 60 s in der Zukunft; `exp` vorhanden und nicht abgelaufen (Pflicht nach dem Standard, Zweitprüfung Cloud-worker2); `jti` vorhanden; `events` enthält `http://schemas.openid.net/event/backchannel-logout` als Objekt; `sid` vorhanden; kein `nonce`. Das Token darf höchstens 8 KB groß sein. Code: `storage/logout_token.py`.
  - Antworten: 200 `{"sitzung_beendet": true, "neu": …}`; 400 `invalid_request` bei einem ungültigen Token; 503 `temporarily_unavailable`, wenn Discovery oder JWKS nicht lesbar sind (die auth-api wiederholt); 501 `backchannel_nicht_eingerichtet` ohne Aussteller. Immer mit `Cache-Control: no-store`.
  - JWKS wird 10 min gehalten. Ein unbekannter `kid` löst höchstens einmal je 60 s ein neues Lesen aus. Ein wiederholt eingespieltes Token ist harmlos, weil das Ende idempotent ist. Deshalb wird keine `jti` gespeichert.
  - Konfiguration, dienstlokal, keine Geheimnisse: `STORAGE_LOGOUT_ISSUER` ist der `issuer` der OIDC-Discovery der Instanz, am Kern `https://auth-api.arkturian.com`, nur `https://`. `STORAGE_LOGOUT_CLIENT_ID` hat die Vorgabe `storage-api` und ist auf allen Instanzen gleich (AuthAPI, 08.12.2026). Am Kern steht der Aussteller im Drop-in `storage-api.service.d/80-backchannel-logout-p52.conf`, gespiegelt in `systemd/`. Auf Kundeninstanzen setzt der Kundenlauf beides, die auth-api trägt den Empfänger ein (Projekt 52, I11/I13).
  - Abhängigkeit: `cryptography` (über google-auth in `requirements.txt`). Kein PyJWT.
  - Live am Kern seit 08.12.2026 16:41:09Z (3e39b32). Über `api-storage.arkturian.com` gemessen: ohne Token 400, kaputtes JWT 400, unbekannter `kid` 400 `unknown kid` (also Discovery und JWKS gelesen, sonst 503).
- **Prüfen:** `tests/test_link_sitzung_7038_i3.py`, `tests/test_backchannel_logout_p52.py`.
- **Rückweg:** Erst muss die cloud-api aufhören, `sitzung` zu senden. Danach wird die storage-api zurückgesetzt. Der alte Stand prüft die HMAC ohne `s`, gebundene Links gäben dort 403. Die Tabelle ist additiv und bleibt stehen.
  Back-Channel Logout allein zurücknehmen: Die storage-api geht auf 5c98c8f zurück. Vorher trägt die auth-api den Empfänger `storage-api` aus, sonst bekommt sie 404 und wiederholt. Die Sperre über `sitzung-ende` der cloud-api wirkt weiter.
  Zuletzt geprobt am 08.12.2026 auf arkserver: zurück auf 49be2d8 um 13:38:25Z, Health grün um 13:38:31Z; wieder vor auf 5c98c8f um 13:38:37Z, Health grün um 13:38:45Z.
- **Live am Kern (08.12.2026, 13:39Z, Probeobjekt 139570, Signierschlüssel rowid 14 `portal-signer`, intern und über `api-storage.arkturian.com`):** gebundener Link 200 mit dem hochgeladenen Inhalt; nach `sitzung-ende` derselbe Link 403 `sitzung_beendet` (GET und HEAD); Link einer zweiten Sitzung und Link ohne Sitzung weiter 200; erneutes Signieren der beendeten Kennung 403; getauschtes `s` 403 `invalid_signature`; `sitzung-ende` ohne Schlüssel 401.

## Eigentum von Objekten übertragen (#5584)

Uploads mit dem Hauptschlüssel gehören `system@api`. Ein Mensch kann sie dann nicht löschen, auch wenn sie für ihn bestimmt sind (Anlass #5563, cerne). Die IDs sollen bleiben, neu hochladen und SQL sind ausgeschlossen.

- **Route:** `POST /admin/storage/eigentum`, nur mit dem **Hauptschlüssel der Instanz** (`require_master_key`, verglichen wird der Schlüssel selbst, nicht sein Name). Benannte Admin-Schlüssel aus `ADMIN_API_KEYS` gehören Bots (Cascade-Delete) und bekommen 403 `nur_hauptschluessel` (Zweitprüfung M1). Ohne Schlüssel, mit einem Mandanten- oder Dienstschlüssel kommt 401.
- **Rumpf:** `{"tenant": …, "owner_email": …, "link_id": … | "ids": [...], "grund": …, "dry_run": false}`.
  - Genau eines von `link_id` und `ids`, höchstens 1000 Objekte, nur Objekte dieses Mandanten.
  - Bei `ids` gilt alles oder nichts: 404 `objekte_fehlen` mit der Liste.
  - `dry_run` liefert den Plan und ändert nichts, legt auch keinen Benutzer an.
- **Zielkonto:** Die auth-api dieser Instanz muss die Adresse als aktiven Menschen kennen. Die Abfrage `GET /api/v1/auth/users/privat?email=` läuft mit der Dienstidentität der storage-api (`STORAGE_API_SERVICE_*`, Recht `users:read-privat`).
  - Unbekannt oder inaktiv: 422 `zielkonto_unbekannt`.
  - Nicht prüfbar (keine Identität, auth-api gestört): 503 `zielkonto_nicht_pruefbar`. Dann ändert sich nichts.
  - Fehlt der Storage-Benutzer, legt ihn derselbe Code an wie `POST /storage/principals/ensure` (`storage/principals.py`): `trust_level=user`, kein Passwort, eigener Schlüssel.
- **Privat bleibt privat:**
  - Verschlüsselte Objekte werden nie übertragen (422 `verschluesselt_nicht_uebertragbar`).
  - Objekte, deren bisheriger Eigentümer ein privates Konto ist, auch nicht (422 `quelle_privat`, Zweitprüfung H2). Die eigenen Maschinenkonten der storage-api (`…@api`, etwa `system@api`, `<tenant>@api`) sind keine Menschen und werden nicht gefragt. Jeden anderen bisherigen Eigentümer muss die auth-api kennen. Sie antwortet auch für ein **inaktives** Konto mit 404 und sagt dann nie „nicht privat“. Unbekannt gibt darum 422 `quelle_unbekannt` (Zweitprüfung H1 zu dce8ea8). Ist die auth-api nicht erreichbar, kommt 503 `quelle_nicht_pruefbar`.
  - Ein privates Zielkonto bekommt keine unverschlüsselten Objekte (422 `privat_konto_unverschluesselt`).
  - `is_public`, `metadata_json` (`private_media`) und `media_grants` bleiben unverändert.
- **Protokoll:** Tabelle `storage_eigentum_log`, eine Zeile je geändertes Objekt: Objekt, Mandant, alter und neuer Eigentümer (ID und Adresse), `durch` (Name des Admin-Schlüssels), `grund`, Zeitpunkt (UTC). Sie wird in derselben Transaktion geschrieben. Scheitert ein Objekt, bleibt alles beim Alten, auch kein neuer Benutzer (Test für Zweitprüfung M2). Objekte, die schon dem Ziel gehören, zählen als `unveraendert` ohne Zeile.
- **Code:** `storage/eigentum.py`, Route in `admin/routes.py`. Prüfen: `tests/test_eigentum_5584.py`.
- **Grenze Maschinenkonten:** Dass ein `…@api`-Konto nie einem Menschen gehört, hängt daran, dass nur die storage-api selbst solche Konten anlegt (`auth.py` für Schlüssel). `POST /storage/principals/ensure` legt sie nur mit einem Dienstschlüssel an, und eine echte Personenadresse endet nicht auf `@api` (Nachprüfung Cloud-worker2 zu 3e39b32).
- **Grenze Alias:** Storage legt den Benutzer unter der übergebenen Adresse an. Eine Alias-Adresse der auth-api ergäbe einen zweiten Storage-Benutzer für denselben Menschen (Zweitprüfung H1). Nimm darum die Hauptadresse des Kontos.
- **Grenze:** „Zielkonto gehört zum Mandanten“ heißt „aktiver Mensch in der auth-api dieser Instanz“. Auf einer Kundeninstanz ist das ihr Mandant. Am Kern trägt eine auth-api mehrere Mandanten, die Mitgliedschaft im einzelnen Mandanten prüft Storage dort nicht. Die auth-api hat dafür noch keine Dienstauskunft.
- **Toter Code entfernt:** Der nie eingebundene `admin_router` in `storage/routes.py` ist weg, mit `transfer_owner_by_link`, `cleanup/*`, `collections*`, `users-with-collections`, `find-by-mac-job` und `trigger-processing`. Die gepflegten Fassungen von cleanup und collections liegen in `admin/routes.py`.
- **Live am Kern:** 3e39b32 seit 08.12.2026 16:41:09Z. Ohne Schlüssel kommt intern 401, von außen sperrt nginx `/admin` (403).
- **Rückweg:** storage-api auf den Stand davor. Die Route fehlt dann. Geprobt ist der Rückweg mit dem Probe-Paar vom 08.12.2026 (13:38Z, Abschnitt oben), das alle Änderungen dieses Tages deckt. Die Tabelle ist additiv und bleibt stehen. Übertragene Objekte behalten ihren neuen Eigentümer. Zurück an einen Menschen geht es über dieselbe Route mit dem alten Eigentümer aus dem Protokoll (`ids` statt `link_id`). Zurück an `system@api` geht nicht, weil es kein Mensch der auth-api ist (422 `zielkonto_unbekannt`). Das Protokoll hält den alten Stand fest.

## Speicherbereich je Privatkunde (Projekt 56, 7128/I4)

Ein Privatkunde hat einen persönlichen Mandanten `user-<uuid12>` (7128/I2). Lädt sein Assistent über das MCP-Gateway hoch, gehört das Objekt `system@api`, trägt `origin_tenant` = seinen Mandanten und eine Bindung an den Bereich des Assistenten. Die Trennung tragen das Objekt-Tor (`_grant_restriction_gate`, #3030), die Wand (`storage/tenant_wall.py`, #4007) und die Verschlüsselung privater Konten (Projekt 39 N1). Drei Löcher sind seit 7128/I4 zu (Befund 7138):

- **Signatur nur am Medienweg:** `?sig=` lässt das Objekt-Tor nur noch bei `GET`/`HEAD` von `/storage/media/{id}` aus, denn nur dort prüft die Route die Signatur selbst. Vorher kam ein eingeschränkter Aufrufer mit `?sig=x` auf jeder Objekt-Route am Tor vorbei, auch bei `DELETE` und `PATCH` (G9).
- **Freigaben öffnen nur das Lesen:** Eine Bindung aus `assets_share` (`granted_via` `share:` oder `share-ro:`) zählt hinter dem Gateway nur für lesende Aufrufe. Ändern und Löschen brauchen eine Bindung aus dem Upload oder einem Umzug. Die Präfixe stehen einmal in `grant_restrict.SHARE_PREFIXES`; auch ein altes `granted_via` = `share` ohne Präfix (eine Zeile am Kern, 30.10.) zählt nur zum Lesen.
- **Die Wand gilt in beide Richtungen:** Ein Objekt eines anderen Mandanten als des Gateway-Schlüssels (`origin_tenant` gesetzt) ändert nur ein Aufrufer, dessen geprüfte Mandanten (`X-Caller-Tenant`, `X-Grant-Scope-Tenants`) ihn enthalten. Vorher traf ein Agent des Betreiber-Mandanten keine Wand und durfte ein öffentliches oder ihm freigegebenes Objekt eines Kunden löschen.
- **Stückweises Hochladen:** Den Bereich (`grant_scope`) legt das erste Stück fest. Ein späteres Stück mit anderem Bereich gibt 409 `scope_changed`. Vorher entschied das erste Stück über die Verschlüsselung und das letzte über die Bindung, so konnte Klartext im Bereich eines privaten Kontos landen.

**Prüfen:** `tests/test_privatkunde_speicher_7128_i4.py` am REST-Pfad (Besitzer liest, ändert, löscht; zweiter Privatkunde, Betreiber-Agent und Freigabe-Empfänger bekommen 404; falsche Signatur am Medienweg 403). Am echten Datenweg mit zwei Prüfkonten belegen es 7128/I11 und I12, die Gegenprüfung macht I10.

**Grenzen:**
- Gateway-Uploads gehören weiter `system@api`. Ein Besitzer je Mensch wäre ein Umbau mit Datenumzug. Die Trennung hängt deshalb an Bindungen und Wand, ohne `X-Grant-Scope-Restrict` (Superadmin, Dienstschlüssel) gelten sie nicht.
- `X-On-Behalf-Of` prüft keinen Mandanten. Im Auftrag handeln nur Dienstschlüssel am Kern, die selbst prüfen. Die Nutzung dieser Schlüssel wird mit #5905 sichtbar.
- Ein Bereich `comm-message:` nennt selbst keinen Inhaber (`privat.py`). comm lädt solche Medien aber immer mit `X-On-Behalf-Of` der Inhaberin hoch, und diese Person zählt für die Verschlüsselung (`_upload_inhaber`). Medien privater Empfängerinnen liegen deshalb verschlüsselt (#6041, Comm 10.12.).

**Rückweg:** Revert, nur Code, keine Daten. Laufende stückweise Uploads verfallen nach der Sitzungsdauer.

## Menschen löschen die Dateien ihrer Agenten (#5585)

Gateway-Uploads gehören `system@api` und sind an den Bereich des Agenten gebunden (`cloud-session:<Name>`). Löschen durfte bisher nur der Eigentümer oder ein Admin, also kein Mensch.

- **Regel:** `_perform_delete` lässt außer Eigentümer und Admin auch eine Person löschen, die als Inhaberin gebunden ist: `cloud-user:<ihre id>` mit `granted_via` aus `routes.BESITZ_VIA` (`upload`, `nachtrag-5585`). Freigaben (`share:`, `share-ro:`, `share`) zählen nicht, Maschinenkonten (`…@api`) nie. Der Weg ist der Portal-Dienstschlüssel mit `X-On-Behalf-Of`. Ändern über die Bindung gibt es nicht, nur Löschen.
- **Neue Uploads:** Das MCP-Gateway nennt bei Agenten-Aufrufen den Besitzer aus `owner_id` als `X-Caller-Person` (Content, eigenes Issue). Dann bindet `_mit_person` ihn beim Upload ohne weitere Änderung hier. Ohne den Kopf bleibt alles wie bisher.
- **Bestand:** `scripts/nachtrag_besitzer_5585.py --csv <liste>` (Probelauf), `--apply`, `--undo`. Die Liste (agent, owner_id, owner_email, seit_utc, grundlage) liefert AuthAPI aus `audit_logs` (`agent_assignment_changed`, seit 13.11.2026 08:10Z). Gebunden werden nur Uploads ab `seit_utc`, also ab dem heutigen Besitzer. Agenten ohne Besitzer bleiben aus. Das Skript ändert und löscht keine bestehende Bindung, `--undo` entfernt genau die eigenen Zeilen. Die Ausgabe nennt Besitzer nur mit `owner_id`.
- **Grenzen:** Agenten, deren Besitz nur „spätestens seit 13.11.“ belegt ist, bekommen ältere Dateien nicht. Darüber entscheidet Cloud. Bereiche umbenannter oder gelöschter Agenten stehen nicht in der Liste und bleiben ungebunden.

**Rückweg:** Code zurücknehmen. Danach löscht wieder nur der Eigentümer. Die Bindungen aus dem Nachtrag entfernt `--undo`.

## Agenten lesen die Dateien ihres Menschen (#7538)

**Zweck:** Ein Agent soll lesen können, was sein Mensch hochgeladen hat oder was für ihn hochgeladen wurde (Alex, 18.12.2026: „privat heißt alle meine Agenten sollen zugreifen können“). Bisher bekam er über `assets_download` nur Dateien im eigenen Bereich `cloud-session:<Name>`.

- **Weg:** cloud-api (`/api/agents/self/media-urls`) signiert zuerst im Bereich des Agenten. Für die übrigen IDs ermittelt sie den Besitzer des Agenten bei auth-api und ruft `POST /storage/sign` im Bereich `cloud-user:<n>` mit `fuer_agent=<Name>` und `agent_mandant=<Mandant des Agenten>`. Das geschieht nur, wenn hinter dem laufenden Zug allein der Besitzer und seine Agenten stehen (Cloud 38027).
- **Regel in storage-api:** `fuer_agent` engt nur ein und öffnet nichts, was der Schlüssel nicht ohnehin darf.
  - Nur Personenbereiche (`cloud-user:`), sonst 422 `fuer_agent_scope`.
  - Der Name umfasst 1–100 druckbare Zeichen, sonst 422 `invalid_fuer_agent`.
  - Pflichtfeld `agent_mandant` (sonst 422 `agent_mandant_fehlt`): Gelesen wird nur ein Objekt dieses Mandanten, gemessen an `origin_tenant`, ohne ihn an `tenant_id` (Cloud 38027). Bei 97 Besitzdateien am Kern fehlt `origin_tenant`; sie liegen alle in arkturian.
  - Es zählen nur Bindungen mit `granted_via` aus `routes.BESITZ_VIA` (`upload`, `nachtrag-5585`). Was andere dem Menschen geteilt haben (`share`, `share-ro`), bleibt für seine Agenten zu.
  - Keine Lesestufen und keine Mandantenlesung: `leser_mandanten` wird nicht beachtet.
  - Verschlüsselte Objekte bleiben zu (`encrypted_sign_not_allowed`), auch für einen Schlüssel mit `may_sign_encrypted`.
- **Prüfen:** Je ausgestellten Link steht `sign-delegiert key=… agent='…' mandant='…' scope=cloud-user:<n> id=<id>` im Journal von `storage-api`. Das Element der Antwort trägt `fuer_agent: true`.
- **Konfiguration:** keine eigene.
- **Grenzen:** Nur Agenten, die an dem Knoten registriert sind, der signiert (am Kern: Agenten des Kerns). Agenten auf mac, studio, tommy und anderen Knoten bekommen über diesen Weg vorerst nichts (`not_granted`), weil ihr Zug am Heimatknoten liegt. Folge: #7543. Auch ein Zug, den ein Dienst begonnen hat (etwa der Weckruf zu einem Issue), bekommt über diesen Weg nichts: Er trägt keinen Besitzbeleg (`zug_beleg`), ebenso wenig jede Nachricht, die aus ihm weitergeht (gemessen am 19.12.2026 00:30Z). Wer Besitzer ist, entscheidet allein cloud-api über auth-api. storage-api kennt keine Agenten. Eine Kennzeichnung „nur der Hochladende“ für einzelne Dateien gibt es noch nicht. Uploads sensibler Agenten, die an ihren Menschen gebunden sind, lesen damit auch seine anderen Agenten.

- **Angaben zur Datei:** Ein mit `fuer_agent` signiertes Element trägt `meta` mit `original_filename`, `mime_type`, `file_size_bytes`, `checksum`, `width` und `height`. `GET /storage/objects/{id}` antwortet dem Agenten für dieselbe Datei weiter mit 404 (Schranke #3030, gegen das Durchzählen). Abgelehnte, öffentliche und ohne `fuer_agent` signierte Elemente tragen kein `meta`.
- **Principal nur nachschlagen:** `POST /storage/principals/lookup {"email": …}` liefert `{id, email}` des Menschen und legt nie einen an (ReviewCodex 38043 M2). Fragen darf nur ein Dienstschlüssel ohne Routenprofil, sonst 403 `not_a_service_key`. Unbekannte Adressen und Maschinenkonten (`…@api`) ergeben 404 `unknown_principal`. Die Adresse steht nur im Rumpf und nie im Journal.
- **Vertrag mit cloud-api:** cloud-api übernimmt aus dem zweiten Aufruf nur Elemente mit `fuer_agent: true` oder `public: true`. Ein älterer storage-api-Stand ignoriert das Feld und signiert im Personenbereich wie für das Portal. Seine Elemente tragen keine Kennzeichnung und werden deshalb verworfen. So ist die Reihenfolge beim Ausrollen und Zurücknehmen gleich.

**Rückweg:** Zuerst den cloud-api-Teil zurücknehmen, dann den storage-Bereich ganz bis zur Basis `5f69e01`. Ohne Aufrufer wirken `fuer_agent` und `/principals/lookup` nicht. Ohne den storage-Bereich findet cloud-api keinen Principal (404) und verwirft ungekennzeichnete Antworten (siehe Vertrag). Nie einen Zwischenstand einzeln mit dem neuen cloud-api-Teil betreiben: `8b6d21d` setzt `fuer_agent: true`, prüft aber noch keinen Mandanten (ReviewCodex 38043 H2). Live am Kern 293d4ed seit 18.12.2026 22:40Z. Zuletzt geprobt am 18.12.2026 am Kern: zurück auf bcaa44c um 22:41:48Z, Health grün um 22:41:54Z; wieder vor auf 293d4ed um 22:42:00Z, Health grün um 22:42:06Z (`storage/routes.py`, `storage/principals.py`). Alle Arbeiter beide Male aktiv. Feld `meta`: live am Kern 2a5162c seit 19.12.2026 01:53Z. Zuletzt geprobt am 19.12.2026 am Kern: zurück auf 293d4ed um 01:53:55Z, Health grün um 01:54:01Z; wieder vor auf 2a5162c um 01:54:07Z, Health grün um 01:54:12Z (`storage/routes.py`). Alle Arbeiter beide Male aktiv. Ohne `meta` fragt das Werkzeug wieder `GET /storage/objects/{id}` ab und bekommt 404.

## Speichernummern nicht zählbar (#5748)

Ohne Schlüssel und ohne Signatur antworten `GET`/`HEAD /storage/media/{id}`, `/storage/media/{id}/trim-bounds`, `/storage/media/{id}/focal` und `GET /storage/objects/{id}` für **jede Nummer, die nicht offen öffentlich ist**, gleich: 403 mit `{"error": "This object is private", "code": "private_media"}`. Dazu zählen fehlende, gelöschte (tombstoned), abgelaufene, nicht öffentliche und `private_media`-Objekte, auch während der Sicherheitsprüfung (vorher 451). Vorher gab es 404 bzw. 401 für das eine und 403 für das andere, und man konnte zählen, welche Nummern belegt sind. Code: `routes._anonym_verbergen`, im HEAD-Weg von `main.py` dieselbe Regel.

- **Warum 403 und nicht 404:** Das Portal holt eine Signatur nur nach einem 403 (cloud-v2 `medienSignatur.ts:254`). Comm, content-api, content-app, markdown-api und die Apple-Apps unterscheiden 403 und 404 nicht (Antworten am 10.12. an #5748).
- **Mit Schlüssel** bleiben die genauen Antworten (404 bei fehlender Nummer). Eine falsche Signatur bleibt 403 `invalid_signature`.
- **Grenze:** Offen öffentliche Objekte bleiben ohne Schlüssel erkennbar, ebenso ihre Sicherheitsprüfung (451). Das ist gewollt, sie sind öffentlich. Bei einer gelöschten, früher öffentlichen Datei zeigt das Portal „nicht freigegeben“ statt „weg“.

**Rückweg:** Revert, nur Code.

## Reservierte Collection `pdf-themes` (#5611)

Die PDF-Themes einer Instanz liegen in der Collection `pdf-themes` (#5605, Entscheid Cloud aad2d093). Was dort liegt, verändert das Erscheinungsbild der Dokumente des Kunden nach außen. Deshalb schreibt sie nur ein Schlüssel des Profils `pdf-themes-schreiber`; das MCP-Gateway gibt ihn nur Aufrufern mit dem Recht `storage:pdf-themes:schreiben` (AuthAPI, Beitrag 7049; auf Kundeninstanzen entscheidet der Inhaber). Die Regel steht an einer Stelle, `storage/sammlungen.py`.

- **Gesperrt für jeden anderen Schlüssel, auch den Hauptschlüssel** (403 `collection_reserved`): Hochladen in die Collection über `upload`, `upload-stream`, `upload-chunk`, `upload-ticket` und `fetch`; `PATCH` mit `collection_id = pdf-themes`; jeder ändernde Aufruf auf einem Objekt der Collection (Tor `_sammlung_gate` am Router). `bulk-delete` lässt die Collection aus. `admin/clean-tenant` löscht wie bisher den ganzen Mandanten samt Collection.
- **Schreiber:** schreibt nur in die Collection und ändert nur ihre Objekte. Ersetzen heißt löschen und neu hochladen.
- **Leser:** listet nur `collection_id=pdf-themes` (sonst 403 `collection_required`), ohne Besitzer-Felder, und liest die Bytes, auch private.
- **Schlüssel anlegen:** `scripts/service_keys.py create --profile pdf-themes-leser` (markdown-api) bzw. `--profile pdf-themes-schreiber` (Gateway) im Bootstrap und Kundenlauf (Cloud-release).

**Prüfen:** `tests/test_pdf_themes_5611.py` (Hauptschlüssel und fremder Schlüssel 403 auf allen Wegen, Schreiber nur dorthin, Leser nur die Collection, auch privat, fremder Mandant nichts, `bulk-delete` lässt aus, beide Profile per Befehl).

**Rückweg:** Revert, nur Code. Ein alter Stand kennt die Profile nicht, solche Schlüssel dürfen dort nichts; die Collection ist dann wieder offen wie jede andere.

## Öffentliche Dateien signieren, wo nginx `sig=` verlangt (#6561)

**Zweck:** Auf Kundeninstanzen lässt der vhost `/svc/storage/storage/media/<id>` nur mit `sig=` durch (`if ($arg_sig = "") { return 403; }`). `POST /storage/sign` gab für öffentliche Dateien bisher die nackte URL zurück; die bekam dort immer 403, und das Portal fragte endlos (#6366, ele 41–44).
- **Konfiguration:** `STORAGE_SIGN_PUBLIC_MEDIA=1` in der Umgebung der storage-api. Er ist dienstlokal: Er bildet die Regel des eigenen nginx ab und gehört in dieselbe Vorlage des Kundenlaufs, die den vhost mit der `sig=`-Regel schreibt (Cloud-release). Am Kern bleibt er aus.
- **Wirkung:** Mit Schalter signiert `/sign` auch öffentliche Dateien (`signed: true`, weiter `public: true`), ohne Grant. Auf die Minute gerundet, damit die URL 60 s gleich bleibt und der Browser-Cache hält. Alle anderen Regeln bleiben, also Mandant, Missbrauch, `private_media` mit Grant und die Verschlüsselung. Cache-Control richtet sich weiter nach dem Objekt.
- **Prüfen:** `/sign` auf eine öffentliche Nummer gibt `signed: true`, und die URL geht über nginx mit 200. Ohne Schalter `signed: false` wie bisher. Tests: `tests/test_sign_public_6561.py`.
- **Rückweg:** Schalter entfernen und storage-api neu starten, oder voriger Commit.
- **Grenze:** Eine abgelaufene öffentliche Datei bekommt eine signierte URL, die die storage-api trotzdem mit 403 ablehnt (wie zuvor die nackte).

## Videos als Stream ohne transcoding-api (#7000)

**Zweck:** Am Kern baut der Dienst `transcoding-api` (:8082, `TRANSCODING_MODE=remote`) die HLS-Streams. Auf Kundeninstanzen gibt es ihn nicht, und der Modus `local` des Pakets `arkturian-transcoding` schreibt nur MP4-Dateien, kein `master.m3u8`. Bis 16.12.2026 bekam dort deshalb kein Video einen Stream, und das Objekt sagte nichts.

**Modus `lokal`:** `storage/hls_lokal.py` baut den Stream mit ffmpeg im Celery-Arbeiter selbst: libx264 und AAC, 6-s-Segmente, Stufen 1080p, 720p und 480p, soweit die Quelle sie füllt (sonst eine Stufe in Quellgröße). Farbangaben der Quelle werden übernommen. Geschrieben wird in einen Temp-Ordner neben dem Ziel; der fertige Satz ersetzt den alten Ordner mit einem Umbenennen. Scheitert der Lauf, bleibt der alte Stream.

**Konfiguration** (dienstlokal, `.env` der Instanz):
- `TRANSCODING_MODE=lokal`. Vorgabe ist `local`; ohne Paket heißt das „nicht eingerichtet“.
- `TRANSCODING_MAX_SEKUNDEN`, Vorgabe 3600. Längere Videos enden mit `failed` und Grund.
- `CELERY_BROKER_URL` und `CELERY_RESULT_BACKEND` mit einer eigenen Redis-Nummer für die Instanz. Die storage-api reiht ein, der Arbeiter nimmt an.

**Arbeiter:** `celery -A celery_app worker -n transcoding@%h --queues=transcoding --concurrency=1 --prefetch-multiplier=1 --max-tasks-per-child=20` mit `CELERY_TASK_MODULES=tasks.transcoding`, dann lädt er die KI-Aufgaben nicht. Benutzer wie die storage-api; er schreibt in `STORAGE_UPLOAD_DIR` und in die Datenbank und liest die Drive-Sichten. Grenzen (`Nice`, `CPUQuota`, `MemoryMax`) setzt die Unit. Einrichten übernimmt der Kundenlauf. **Die Unit braucht `PYTHONPATH=<Code-Ordner>`** wie `celery-worker` am Kern: `celery -A` legt den Ordner nur beim Laden in `sys.path`, die Aufgabe lädt `models` erst beim Lauf (cerne, 17.12.2026: jede Aufgabe brach mit `No module named 'models'` ab).

**KI-Arbeiter (`STORAGE_KI_ARBEITER`):** Nur mit `STORAGE_KI_ARBEITER=an` werden KI-Aufgaben (`ai_analysis`, `embeddings`) eingereiht. Ohne den Wert, so auf Kundeninstanzen, wird nichts eingereiht und kein Objekt auf `pending` gesetzt. Sonst stünde es für immer auf 451, und ein später gestarteter Arbeiter arbeitete einen bezahlten Rückstand ab. Ein ausdrücklicher Auftrag (`ai_mode` außer `none`, `analyze`, `analyze-async`) bekommt vor dem Speichern 503 `ki_nicht_eingerichtet`. `/health` meldet `ki_arbeiter`. **Am Kern und auf oneal muss `STORAGE_KI_ARBEITER=an` in der `.env` des Code-Ordners stehen, bevor dieser Stand ausgerollt wird.** Alle Dienste der storage-api lesen sie über `config.py`.

**Zeitgrenze:** Der Task bricht nach 55 min ab (`soft_time_limit`), `transcoding_error` sagt das. Anhalten des Arbeiters: `KillSignal=SIGQUIT`, dann legt Celery die Aufgabe zurück (Kundenlauf).

**Sichtbarer Grund:** Gibt es keine Umwandlung (Modus aus, ffmpeg fehlt, Paket fehlt) oder ist die Warteschlange nicht erreichbar, bekommt das Video `transcoding_status=nicht_eingerichtet` und den Grund in `transcoding_error`. Das Hochladen scheitert daran nicht. Webseiten-Abgleich und Upstream reihen solche Objekte beim nächsten Lauf wieder ein. Gibt die Aufgabe nach ihren Wiederholungen auf, solange das Objekt noch `queued` oder `processing` zeigt, sagt es das ebenfalls: bei einem fehlenden Modul (`ImportError`, Fehler im Aufbau des Arbeiters) `nicht_eingerichtet`, das der Nachhollauf nach der Reparatur selbst wieder einreiht; sonst `failed` mit Grund, ohne automatische Wiederholung.

**Welche Wege einreihen (#7623):** `upload`, `fetch`, `upload-ticket` und `upload-chunk` reihen jedes Video ein, auch mit `ai_mode=none`. Bis 19.12.2026 taten Ticket und stückweiser Upload das nur, wenn eine Analyse verlangt war, ihre Videos blieben ohne Stream. `upload-stream` leitet absichtlich nichts ab. Verschlüsselte Objekte bekommen auf keinem Weg einen Stream. Test: `test_ticket_videos_7623.py`. Rückweg: Commit zurücknehmen, vorhandene Streams bleiben nutzbar (geprobt am 19.12.2026 mit a3fdc4b, siehe „Paket nur für Linux“).

**Bestand:** `python scripts/hls_nachholen.py [--mandant …] [--auch-fehlgeschlagen] [--haengend-stunden N] [--apply]` im Code-Ordner, als Benutzer und mit der `.env` der storage-api. Ohne `--apply` wird nur gezählt. `--haengend-stunden N` (nur von Hand, N ≥ 2) nimmt auch Videos mit, die seit N Stunden unverändert auf `queued` oder `processing` stehen, deren Aufgabe also verloren ist (etwa vor diesem Stand aufgegeben). Jeder Versuch setzt beim Start `updated_at` neu, auch ein wiederholter oder nach einem Neustart des Arbeiters neu zugestellter (#7000 H1); ein Versuch dauert höchstens eine Stunde. Von Hand nur, wenn der Arbeiter nichts in Arbeit hat und die Warteschlange leer ist, wie im Kundenlauf. Läuft der Arbeiter mit einem langen Rückstand, N größer wählen, sonst wird doppelt eingereiht. Referenzen werden vorher wie beim Registrieren geprüft.

**Prüfen:** `celery -A celery_app inspect active_queues -d transcoding@<host> --timeout 5` (mit `.env` und `CELERY_TASK_MODULES=tasks.transcoding`) nennt die Warteschlange `transcoding`. Tests: `tests/test_hls_lokal_7000.py`, `tests/test_videoarbeiter_7000.py`.

**Rückweg:** voriger Commit, keine Migration. Der vorige Stand kennt `nicht_eingerichtet` nicht und holt solche Objekte nicht selbst nach. Nach dem Zurückgehen deshalb einmal als Benutzer der storage-api: `sqlite3 <storage.db> "UPDATE storage_objects SET transcoding_status=NULL, transcoding_error=NULL WHERE transcoding_status='nicht_eingerichtet'"`. Danach reihen Abgleich und Upstream sie wieder ein. Ab 73be177 (aufgegebene Aufgaben, `--haengend-stunden`): voriger Commit 4e58976, die Objekte behalten ihren Stand. Zuletzt geprobt am 18.12.2026 am Kern: zurück auf 4e58976 um 23:04:52Z (17.12., UTC), Health grün um 23:04:58Z; wieder vor auf 73be177 um 23:05:05Z, Health grün um 23:05:12Z. Alle Arbeiter beide Male aktiv. Ab afe1f3b (jeder Versuch setzt `updated_at`, #7000 H1): voriger Commit 73be177, nur `tasks/transcoding.py`; geprobt am 18.12.2026 am Kern: zurück um 01:55:04Z, Health grün 01:55:10Z; wieder vor 01:55:15Z, Health grün 01:55:21Z.

**Grenzen:** Steht ein Video mit älterem Stream auf `nicht_eingerichtet` (neue Bytes, Warteschlange fehlte), zeigt `/storage/media` den alten Stream nicht mehr an, bis die neue Umwandlung fertig ist. Ein `STORAGE_KI_ARBEITER` außer an/aus hält den Start an (`ValueError`). Nach dem Ausrollen am Kern und auf oneal `/health` auf `ki_arbeiter: true` prüfen.

## HLS privater Videos nur signiert (#6125)

nginx liefert Playlists und Segmente (`.m3u8`, `.ts`) direkt aus dem Upload-Verzeichnis. Bis #6125 prüfte es dabei nichts. Wer die HLS-Adresse eines privaten Videos kannte, spielte es ohne Anmeldung und ohne Ablauf ab. Jetzt fragt nginx vor jedem HLS-Abruf storage-api (`auth_request` auf `GET /storage/hls-zugang`, Code `storage/hls_zugang.py`) und liefert nur bei 200:

| Verzeichnis gehört zu | ohne Signatur | mit Signatur dieses Objekts |
|---|---|---|
| öffentlichem Objekt | 200 | 200 |
| privatem Objekt (`is_public=0` oder `private_media`) | 403 | 200, solange gültig und die Sitzung des Links offen ist |
| gelöschtem, abgelaufenem, gesperrtem (`abuse_status=hit`) oder verschlüsseltem Objekt, oder keinem | 403 | 403 |

- **Signierte Adresse:** `{VOD_BASE_URL}/hs/<id>.<exp>.<kid>.<sig>[.<s>]/media/<tenant>/<verzeichnis>/master.m3u8`. Die MAC ist HMAC-SHA256 über `hls:<id>:<exp>:<kid>[:<s>]`, mit den Schlüsseln von `/storage/sign` (`STORAGE_SIGN_SECRETS`). Sie gilt 4 h. Die Playlists verweisen relativ, Varianten und Segmente erben den Pfad.
- **Wer sie bekommt:** Für private Objekte geben `X-HLS-URL` (GET/HEAD `/storage/media/{id}`, auch mit signiertem Link), `hls_url` in `GET /storage/objects/{id}` und `/storage/list` sowie `video.hls` in den Refs die signierte Adresse aus. Ein signierter Link mit Sitzung (`s`) gibt sie an diese Sitzung gebunden weiter. Öffentliche Objekte behalten ihre Adresse.
- **Zuordnung:** Ein Verzeichnis gehört dem Objekt, dessen `object_key`-Stamm es nennt (`<Stamm>` bzw. `<Stamm>_transcoded`, im selben Mandanten), und jedem Objekt, dessen `hls_url` darauf zeigt. Das zweite gibt es beim Ersetzen eines Videos (Kontext `video-replace-<id>`): Das Original spielt das Verzeichnis der Ersatzkopie. Am Kern war das am 10.12. genau ein Fall (102893 öffentlich, 102943 privat). Ohne Signatur geht ein Verzeichnis durch, sobald eines dieser Objekte offen öffentlich und nicht gelöscht ist; eine Signatur muss zu einem von ihnen gehören.
- **Zwischenspeicher:** Die Zuordnung Verzeichnis → Nummern wird 60 s zwischengespeichert, nur wenn sie etwas findet. Die Objekte selbst werden bei jedem Abruf gelesen. Wird ein Video privat, gilt das sofort. Eine ungecachte Zuordnung kostet am Kern etwa 33 ms je Abfrage.
- **Log:** `/hs/<token>/` wird im Zugriffslog geschwärzt (`/etc/nginx/conf.d/00-token-redact.conf`, Variablen `$request_redacted_hs`/`$referer_redacted_hs`).

**Konfiguration:** keine eigene. `STORAGE_SIGN_SECRETS` und `STORAGE_SIGN_ACTIVE_KID` wie bei `/storage/sign`. Ohne sie bekommt ein privates Objekt gar keine HLS-Adresse, nie die dauerhafte unsignierte (#3029). Der Übergangsschalter `HLS_SIGNIERT` aus 513e164 ist seit #6139 wieder weg.

**Wer HLS ausliefert:** storage-api selbst liefert keine HLS-Dateien aus, das tut nur nginx per `alias`. Die Kundeninstanzen haben keine HLS-Location: Dort gibt es keinen Stream, weder öffentlich noch privat (Cloud-release, gemessen 10.12.2026 an allen sieben). **Wer nginx eine HLS-Location gibt, muss die Bausteine unten mitnehmen.** Sonst ist jedes private Video offen.

**nginx (Kern: `sites-available/storage-api` und `vod-arkserver`; Kunden: dieselben Bausteine im Kundenlauf):**

```nginx
location = /_hls_zugang {
    internal;
    proxy_pass http://127.0.0.1:8080/storage/hls-zugang;
    proxy_pass_request_body off;
    proxy_set_header Content-Length "";
    proxy_set_header X-Original-URI $hls_pfad;   # normalisierte $uri des Hauptabrufs
}
location = /storage/hls-zugang { return 404; }
# signiert, VOR den unsignierten Regex-Locations (erste passende gewinnt):
location ~ ^/uploads/storage/hs/[^/]+/(?<hls_sseg>media/.+\.ts)$ {
    set $hls_pfad $uri;
    auth_request /_hls_zugang;
    alias /mnt/backup-disk/uploads/storage/$hls_sseg;
    add_header 'Cache-Control' 'private, max-age=14400' always;   # nie public
    # CORS wie bisher, types { video/mp2t ts; }
}
# … dasselbe für .m3u8 mit 'private, no-cache'
# in JEDE bisherige HLS-Location (auch die verschachtelten auf vod):
    set $hls_pfad $uri;
    auth_request /_hls_zugang;
```

Auf dem vod-Host heißt der signierte Weg `/hs/<token>/media/…` ohne `/uploads/storage`. `set` muss in jeder verschachtelten Location stehen, nginx erbt es nicht.

**Prüfen:**
- `tests/test_hls_privat_6125.py`: öffentlich offen; privat ohne Signatur 403; mit eigener Signatur 200; fremde, abgelaufene oder gefälschte Signatur 403; eine Lese-Signatur zählt nicht; beendete Sitzung 403; gelöscht, verschlüsselt, unbekannt und `..` 403; privat schalten wirkt sofort; signierter HEAD gibt eine signierte Adresse, die durchkommt.
- Live: `master.m3u8` eines privaten Videos ohne Signatur 403, über `X-HLS-URL` eines signierten HEAD 200; ein öffentliches Video unverändert 200.

**Rückweg:** Code: Revert bzw. Release zurück. nginx am Kern: die Dateien aus der Sicherung (`~/probes/hls-6125/nginx-vorher-*`) zurück, `nginx -t`, reload. Daten ändern sich nicht.

**Grenze:** Wer eine signierte Adresse hat, kann sie 4 h nutzen und weitergeben, wie einen signierten Link. Eine Adresse an einer Sitzung endet mit ihr.

## Instanz oneal (aiserver): von Hand gehoben (#4516)

oneal läuft nicht über den Kundenlauf, sondern als eigener Dienst unter `/var/www/storage-api` auf aiserver. Unit `storage-api` (uvicorn :8001, User gsgbot) und `celery-worker`, SQLite `/var/lib/storage-api/storage.db`. Ausgerollt wird von Hand per SSH, nie über `deploy-aiserver` in `deploy.yml`: Dessen `git clean -fd` und `reset --hard` würden die lokale `requirements.txt` verwerfen.

- **Stand:** f6036b3, seit 15.12.2026 19:58:31Z (#6803, zweitgeprüft in #6799), vorher 3e39b32 (08.12., #4516).
- **Heben:** `wechsel.sh <volle SHA>` aus dem Bot-Home von Storage (`oneal-6803/`). Es setzt die abweichende Zeile der `requirements.txt` neu, prüft `import main`, startet beide Units neu und wartet auf Health. Neue Pakete installiert es nicht; vorher `requirements.txt` beider Stände vergleichen.
- **Lokal abweichend:**
  - Die Zeile für mac-transcoding steht als lokaler Pfad in `requirements.txt`, ab #7418 in `requirements-transcoding.txt`.
  - `.env` setzt `STORAGE_REFERENCE_ROOTS` und `STORAGE_REFERENCE_TENANT_ROOTS` (gsg unter `/mnt/bilder`).
  - `DEFAULT_TENANT_ID` ist nicht gesetzt; der Start warnt deshalb, das Verhalten ist gewollt unverändert.
- **`cryptography` muss im venv liegen.** Seit der Verschlüsselung (#3230) importiert main `storage.encryption`, und `requirements.txt` nennt `cryptography` nicht. Am Kern kommt es über google-auth mit, auf aiserver nicht (google-auth 2.45). Dort von Hand installiert: `cryptography==49.0.0`, wie am Kern. Ohne das Paket startet der Dienst nicht (`ModuleNotFoundError`). Vor jedem Neustart deshalb zuerst `venv/bin/python -c "import main"` prüfen.
- **Mandantenschlüssel:**
  - Aktiv sind nur rowid 4 (gsg, fp a7724022705f, rein serverseitig) und der Master.
  - rowid 1–3 und der alte gsg-Wert bleiben mit `is_active=0` stehen (Cloud-Security).
  - `tenant_config.json` ist aus beiden Arbeitsbäumen entfernt; sie liegt nur in der Sicherung (0600).
  - `TENANT_LEGACY_IMPORT` und `TENANT_LEGACY_SNAPSHOT` sind nicht gesetzt.
- **Eigene Adressen:** `STORAGE_OUTBOUND_DENY_IPS` ist nicht gesetzt. Die Vorgabe in `storage/safe_fetch.py` enthält 62.225.187.68 und .66 schon. Ein gesetzter Wert würde die Vorgabe ersetzen, nicht ergänzen.
- **Prüfen** (Skripte im Bot-Home von Storage unter `oneal-4516/`; Schlüssel nur über Kopf-Dateien):
  - `probe.sh`: Health, öffentlich 8739 und Referenz 35537 anonym 200; privat 6615 anonym 403/404, mit gsg-Schlüssel 200; gsg auf `/tenants/keys` 403 (vorher 200); Master 200.
  - `altwerte.sh`: die vier Altwerte aus dem nginx-Riegel direkt an :8001; `kg/stats` 401, 6615 403.
  - `upload-probe.sh`: Hochladen, Lesen und Löschen eines eigenen privaten Probeobjekts.
  - `oneal-6803/ersetzen-probe.sh`: `replace-image` und `PUT /storage/files/{id}` an einem eigenen Probebild mit dem gsg-Schlüssel, beide 200 (bis 3e39b32: 503, #6788).
- **Rückweg:**
  - Ausführen: `wechsel.sh` mit der vollen SHA des alten Stands.
  - Sicherung vor f6036b3: `/var/backups/storage-api-6803-20261215T195745Z/` (root 700). Darin Code ohne venv als tar, `storage.db`, `pip-freeze.txt` und `HEAD`. Das venv ist unverändert; mit venv liegt die Sicherung vom 08.12. unter `storage-api-4516-20261208T190635Z/`.
  - Zuletzt geprobt am 15.12.2026: zurück auf 3e39b32 Neustart 19:58:24Z, Health 200 um 19:58:27Z; wieder vor auf f6036b3 Neustart 19:58:31Z, Health 200 um 19:58:33Z. 8739 und 35537 beide Male 200.
  - Daten bleiben erhalten: Die neuen Tabellen und Spalten von main stören 38dc938 nicht, gemessen beim Rückweg.
  - Davor geprobt am 08.12.2026:
    - zurück auf 38dc938: Neustart 19:09:50.02Z, Health 200 um 19:09:52.31Z;
    - wieder vor auf 3e39b32: Neustart 19:09:52.55Z, Health 200 um 19:09:57.40Z;
    - Medien 8739 und Referenz 35537 beide Male 200.
- **Grenzen:**
  - Der nginx-Riegel `zz-3597-aiserver-riegel.conf` darf laut seinem Kommentar weg, seit aiserver auf #2911+ läuft. Das entscheidet Cloud-Operator.
  - Die Back-Channel-Abmeldung und die Eigentum-Route sind auf oneal nicht eingerichtet (501 bzw. 503).
