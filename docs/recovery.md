# Offline záloha a obnova

Příkazy používají úplnou kopii `/data`, nikoli SQLite Backup API. Denní scheduler
musí nejprve zastavit aplikaci, vypnout plánování údržby a počkat na dokončení
již běžících CLI úloh. `--offline` je potvrzení této podmínky, není procesní zámek.
Příkazy kontrolují změny obsahu během kopie, ale nenahrazují zastavení zápisů.
Při chybě se služba automaticky nespouští; neúplný cíl se nepoužívá.

## Denní záloha

Následující příkazy jsou pro POSIX shell na Docker hostiteli. Nastavte skutečný
název zdrojového volume a image připnutý digestem. Žádný příkaz nemaže volume.
Zálohy a scratch mají vlastní volumes; zdroj je při záloze připojen jen pro čtení.

```sh
export OTA_IMAGE='registry.example/ota@sha256:REPLACE_WITH_IMAGE_DIGEST'
export OTA_SOURCE_VOLUME='REPLACE_WITH_ACTUAL_DATA_VOLUME'
export OTA_BACKUP_VOLUME='ota-offline-backups'
export OTA_SCRATCH_VOLUME='ota-recovery-scratch'
export OTA_BACKUP_ID="$(date -u +%Y%m%dT%H%M%SZ)"

# Zastavte hostitelský timer údržby a vyčkejte dokončení již běžící úlohy.
docker compose stop ota-server
docker volume create "$OTA_BACKUP_VOLUME"
docker volume create "$OTA_SCRATCH_VOLUME"
docker run --rm --network none --user 0:0 --entrypoint sh \
  -v "$OTA_BACKUP_VOLUME:/backups" -v "$OTA_SCRATCH_VOLUME:/scratch" \
  "$OTA_IMAGE" -c 'chown 10001:10001 /backups /scratch; chmod 700 /backups /scratch'
docker run --rm --network none --read-only --cap-drop ALL \
  -e PUBLIC_BASE_URL=https://recovery.invalid -e DATA_DIR=/data -e TMPDIR=/scratch \
  -v "$OTA_SOURCE_VOLUME:/data:ro" -v "$OTA_BACKUP_VOLUME:/backups" \
  -v "$OTA_SCRATCH_VOLUME:/scratch" "$OTA_IMAGE" \
  offline-backup "/backups/$OTA_BACKUP_ID" --server-version "$OTA_IMAGE" --offline
# Teprve po úspěchu podle provozního plánu obnovte službu a timer údržby.
```

Výsledkem je `manifest.json` a celý adresář `data/`, včetně dočasných souborů,
neodkazovaných binárek a přítomných `ota.sqlite-wal` / `ota.sqlite-shm`.
Manifest obsahuje UTC čas, explicitní verzi image, revizi schématu, velikost a
SHA-256 každého souboru a výsledek kontrol. Vzniká až po úspěšné kontrole.
Neplatný zdroj ani starší schéma se neopravuje automaticky. Symlinky a speciální
soubory jsou odmítnuty. Existující záloha se nepřepisuje.

Zdrojová DB se nikdy neotevírá přes SQLite. Kontrola proběhne nad další soukromou
kopií, kde může SQLite přehrát WAL a měnit SHM bez zásahu do zdroje nebo zálohy.
Zajistěte oddělený šifrovaný scratch disk pro celou kopii `/data`; produkční
`/tmp` tmpfs s limitem 64 MiB pro větší DB nestačí. Nastavte `TMPDIR=/scratch`.
Adresář záloh má na POSIX práva 0700. Na Windows nastavte odpovídající ACL.
DB obsahuje hashované přihlašovací údaje, session a identifikátory zařízení.
Přeneste zálohy do úložiště šifrovaného při přenosu i v klidu s omezeným přístupem
a spravovanými klíči; tento příkaz sám nešifruje. Hash manifestu neověřuje původ
zálohy: úložiště musí chránit i manifest před neoprávněnou změnou.

## Obnova do jiného volume

Použijte image kompatibilní s revizí zálohy. Nejprve obnovte s původním image a
teprve pak případně proveďte řízený upgrade. Nikdy nemountujte původní volume jako
zapisovatelný cíl zkoušky. Nový volume musí být prázdný; přípustné jsou pouze
prázdné adresáře `firmware/` a `tmp/`, které Docker přebírá z image.

```sh
export OTA_RESTORED_VOLUME="ota-restored-$OTA_BACKUP_ID"
docker volume create "$OTA_RESTORED_VOLUME"
docker run --rm --network none --user 0:0 --entrypoint sh \
  -v "$OTA_RESTORED_VOLUME:/data" "$OTA_IMAGE" \
  -c 'chown 10001:10001 /data; chmod 700 /data'
docker run --rm --network none --read-only --cap-drop ALL \
  -e PUBLIC_BASE_URL=https://recovery.invalid -e DATA_DIR=/data -e TMPDIR=/scratch \
  -v "$OTA_RESTORED_VOLUME:/data" -v "$OTA_BACKUP_VOLUME:/backups:ro" \
  -v "$OTA_SCRATCH_VOLUME:/scratch" "$OTA_IMAGE" \
  offline-restore "/backups/$OTA_BACKUP_ID" --offline
docker run --rm --network none --read-only --cap-drop ALL \
  -e PUBLIC_BASE_URL=https://recovery.invalid -e DATA_DIR=/data -e TMPDIR=/scratch \
  -v "$OTA_RESTORED_VOLUME:/data:ro" -v "$OTA_SCRATCH_VOLUME:/scratch" \
  "$OTA_IMAGE" recovery-verify
```

Před zápisem do cíle se ověří úplný seznam souborů a jejich hash, přesná revize
schématu, `PRAGMA integrity_check`, `PRAGMA foreign_key_check` a velikost i hash
všech referencovaných binárek včetně stažených vydání. Neznámá revize, chybějící
či poškozený firmware, nebezpečná cesta nebo poškozená DB znamenají chybu.
Obnova ponechá přihlašovací údaje správce a device tokeny, odstraní všechny
správcovské session a uloží audit `recovery.restore`. JSON výstup obsahuje počet
zneplatněných session, počty historických záznamů, obnovenou revizi, verzi zdroje,
UTC čas a trvání obnovy. Při chybě po zahájení kopie cíl nepřipojujte do provozu;
použijte nový prázdný volume. Obnova není atomická vůči výpadku disku.

Izolovanou testovací instanci vystavte pouze přes lokální testovací TLS proxy,
bez připojení produkční proxy a zařízení. Ověřte starou session (401), nové
přihlášení původním heslem, čtení potvrzené i neúspěšné historie a stažení
testovacího firmware se stejným SHA-256. `recovery-verify` nenahrazuje HTTP testy.
Před přepnutím ručně zkontrolujte všechna aktivní přiřazení a odvolané tokeny.
Snapshot může předcházet jejich odvolání; obnovte seznam odvolání z novějšího
nezávislého záznamu nebo tokeny znovu odvolejte. Prověřte také nabídky a otevřené
pokusy a případně zrušte nežádoucí přiřazení podporovaným API. Report ukazuje
počty přiřazení a odvolaných tokenů, nedokazuje jejich aktuálnost.

## Upgrade a návrat po nezdařené migraci

1. Připněte starý i nový image digest a uschovejte konfiguraci mimo `/data`.
   Zastavte službu i údržbu a vytvořte ověřenou zálohu starým image.
2. Obnovte ji do nového izolovaného volume starým image. Nad novým volume spusťte
   `ota-server db upgrade` novým image. Původní volume zatím neměňte.
3. Spusťte `recovery-verify` novým image, HTTP kontroly a kontrolu historie.
   Při úspěchu přepněte konfiguraci služby na nový volume a image. Neprovozujte
   obě instance proti produkčním klientům současně.
4. Při chybě migrace nebo ověření nespouštějte `serve` nad poškozenou kopií.
   Starý image lze použít jen s jeho přesnou podporovanou revizí. Nedělejte
   ruční změnu `alembic_version` ani neověřený downgrade.
5. Pro návrat použijte starý kompatibilní image nad původním nezměněným volume
   nebo znovu obnovte předmigrační zálohu do dalšího prázdného volume. Obnovená
   data zkontrolujte a před připojením klientů zrušte session a zkontrolujte
   přiřazení/tokeny jako při běžné obnově. Zápisy přijaté po snapshotu se ztratí.

## Ověřovací protokol

Automatické izolované testy: `python -m pytest tests/test_recovery.py -q`.
Na Windows / Python 3.12.12 dne 2026-12-14 prošlo 9 scénářů: raw kopie s WAL/SHM,
zachování hashů zdroje i zálohy, čitelný potvrzený a neúspěšný výsledek,
zachování odvolaného device tokenu, neplatná stará session a funkční nové
přihlášení, historie obou OTA výsledků přes autentizované HTTP API a stažení
firmware autorizované device tokenem se stejným SHA-256. Negativní scénáře
odmítly chybějící/poškozený firmware, neznámou revizi,
poškozenou SQLite DB, cizí klíč bez rodiče, upravený manifest, nebezpečnou cestu,
neprázdný cíl a vnořený cíl. Žádný test nepoužívá produkční volume.

Pro každou Docker zkoušku archivujte manifest a JSON report obnovy spolu s
digestem obou image, verzí Docker/Python/SQLite, použitými testovacími volumes,
UTC časem a naměřenou dobou obnovy. Zaznamenejte HTTP výsledky, SHA-256 stažených
bajtů, kontrolu historie, tokenů a staré session a potvrzení stejného hash seznamu
původního volume před/po zkoušce. Pro negativní zkoušku použijte další kopii zálohy:
poškoďte binárku nebo revizi DB; očekávejte nenulový exit před spuštěním serveru.
Simulace neznámé revize testuje odmítnutí po nezdařené migraci; nenahrazuje
ověření každé budoucí konkrétní migrace. Ověření ARM64 a výkonu při produkčním
objemu dat je samostatný krok. Protokol Docker zkoušky doplňuje
[ověření etapy 6](stage6-validation.md).

## Návrhy MCP při obnově

Obnova v jedné transakci se zrušením správcovských session uzavře všechny
čekající návrhy MCP jako `failed` s kódem `recovery_restored`. Vyplní čas a aktéra
`offline-recovery`; původní koncové stavy a deduplikační záznamy zachová.
Audit `recovery.restore` i JSON report uvádí `invalidated_mcp_changes`.
Po obnově je nutné požadovanou změnu znovu navrhnout s novým `request_id`
a znovu schválit. Zdrojová záloha se při tomto kroku nemění.
