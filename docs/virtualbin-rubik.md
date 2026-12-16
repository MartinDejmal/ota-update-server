# Soptík · OTA server na virtualbin a RUBIKu

Tento postup připíná původní verzi bez MCP. Pro upgrade na schéma `0006_mcp_changes` a privátní MCP použij [provozní postup etapy F](mcp-operations.md).

Zadání pro InfraOps. Nasazuj jednu instanci Docker Compose, jeden worker.
Výchozí revize po PR #35 je `d7d45be8e4e387d5d0ae5397e54e60cfcca1b3ea`,
schéma `0005_maintenance`. Pracuj v samostatném projektu `ota-prod`.
Nesahej na jiné stacky, stávající exporty ani přiřazení aktualizací zařízením.

## 1. Umístění dat

| Umístění | Obsah | Přístup |
|---|---|---|
| virtualbin, lokální Docker volume `ota-prod_ota-data` | `/data/ota.sqlite` včetně WAL/SHM, `/data/firmware` a `/data/tmp` | OTA server RW, offline záloha RO |
| virtualbin, `/srv/ota-backup` | Dočasná kopie, pracovní prostor a izolovaný test obnovy | Jen zálohovací úlohy |
| RUBIK, vyhrazený ZFS dataset přes NFSv4 | Úplné ověřené archivy a snapshoty | virtualbin při přenosu a obnově |

Použij stávající [compose.yaml](../compose.yaml) bez úprav a bez override.
Pojmenovaný svazek přežije výměnu kontejneru. Vždy používej projekt
`ota-prod`, aby Compose připojil stejná data. Nepoužívej `down -v`.
NFS nepřipojuj do aplikačního kontejneru. Dostupnost RUBIKu nesmí podmiňovat
start ani běh OTA serveru. [SQLite ve WAL režimu](https://sqlite.org/wal.html#overview)
zůstane na lokálním souborovém systému. [Publikace firmwaru](../app/firmware/artifacts.py)
potřebuje pevné odkazy mezi `tmp` a `firmware` na stejném svazku.

Z inventáře doplň skutečný FQDN, IP proxy a virtualbin, dataset, cestu exportu,
kapacitu, okno odstávky, RPO a RTO. Příklady předpokládají Bash na Linuxu.

## 2. RUBIK a virtualbin

- Na virtualbin ověř lokální úložiště Dockeru, volné místo a dostupnost
  `rsync`, `findmnt` a `setpriv`. Na lokálním disku připrav
  `/srv/ota-backup` a jeho podadresáře `scratch` a `outgoing` s vlastníkem
  10001:10001 a režimem 0700. Počítej s místem na archiv, ověřovací kopii
  i obnovu vedle živých dat. Příkazy zálohy spouštěj jako root na hostiteli.
- Na RUBIKu vyhraď ZFS dataset pro zálohy OTA. Nastav kvótu, rezervu
  na snapshoty, kompresi podle politiky NAS a `sync=standard` nebo přísnější.
  Povol NFSv4 RW jen z virtualbin přes privátní síť, zachovej root squash.
  Připrav v exportu adresář `archives` s právy 0700 pro UID/GID 10001.
  Zajisti šifrování citlivých dat a druhou kopii mimo RUBIK.
- Na virtualbin připrav prázdný mountpoint `/mnt/rubik/ota-backup` vlastněný
  rootem. V konfiguraci mountu použij skutečnou cestu exportu a volby
  `rw,hard,_netdev,noauto,nofail,nosuid,nodev,noexec`. Připojení a odpojení
  řídí zálohovací úloha. Pod nepřipojeným mountpointem nezakládej `archives`.

## 3. Sestavení a první start

V čistém checkoutu na virtualbin (např. `/opt/ota-server`) ověř původ repozitáře
`https://github.com/MartinDejmal/ota-update-server` a checkout uvedeného SHA.
Předpokládá se HTTPS proxy na hostiteli. Zajisti platný certifikát a DNS dostupné
z ESP32. Pro jinou topologii se řiď [provozní příručkou](operations.md).
Neobsazuj porty 80/443 druhou proxy.

Do `/etc/ota/production.env` (0600) vlož skutečné hodnoty místo příkladů.

```dotenv
PUBLIC_BASE_URL=https://ota.example.invalid
TRUSTED_PROXY_IPS=192.0.2.1
OTA_PORT=8000
DISPLAY_TIMEZONE=Europe/Prague
```

Důvěřuj pouze ověřené adrese proxy viděné kontejnerem. Ověř, že
`dc config` uvádí lokální pojmenovaný svazek na `/data` a port jen na localhostu.

```bash
set -euo pipefail
cd /opt/ota-server
test "$(git rev-parse HEAD)" = d7d45be8e4e387d5d0ae5397e54e60cfcca1b3ea
test -z "$(git status --porcelain)"
dc() { docker compose -p ota-prod --env-file /etc/ota/production.env \
  -f compose.yaml "$@"; }
dc config
dc build ota-server
dc run --rm --no-deps --entrypoint python ota-server -c 'import sqlite3; print(sqlite3.sqlite_version)'
```

Zaznamenej image ID a prověř bezpečnostní aktualizace image včetně
[opravy WAL-reset](https://sqlite.org/wal.html#the_wal_reset_bug) podle verze balíčku
distribuce a případných backportů. Při chybějící opravě vyžádej aktualizovaný
otestovaný image před ostrým provozem. Nepřepisuj připnuté závislosti na serveru.

Jen pro novou prázdnou instalaci po všech kontrolách spusť následující příkazy.
Pro upgrade nejdřív vytvoř a ověř zálohu **původním image** podle jeho schématu.
U starší verze bez CLI pro zálohu uchovej offline kopii celého volume a původní image.
Nečíslovanou databázi prototypu nemigruj automaticky.

```bash
dc run --rm --no-deps ota-server db upgrade
dc run --rm -it --no-deps ota-server admin create
dc up -d --wait ota-server
dc ps
dc exec -T ota-server ota-server maintenance audit
```

Heslo vlož interaktivně, ulož do správce tajemství. Do ticketu nepatří hesla,
cookies ani tokeny. Compose používá `restart: unless-stopped`. Ověř při řízeném
restartu, že služba naběhne i bez připojeného NFS a zachová historii i binárky.

## 4. HTTPS a přejímka

- Publikuj pouze HTTPS přes proxy na `127.0.0.1:8000` (nebo zvolený OTA_PORT).
  Ověř z jiné stanice, že port backendu není dostupný. Omez `/admin` a
  `/api/v1/admin` včetně podcest na správní síť nebo VPN.
  Odstraň podvržené forwarding hlavičky, nastav skutečnou IP, Host a HTTPS.
  Nezapisuj citlivé hlavičky, těla ani query do logů. Vypni cache, kompresi,
  přesměrování a transformace firmwaru. Povol alespoň 9 MiB pro výchozí upload.
- Ověř HTTP 200 na `/health/live` a `/health/ready` z monitoringu, důvěryhodný
  řetězec certifikátů bez vypnutí validace a přihlášení na `/admin/login`.
  Ověř zákaz správy z nedůvěryhodné sítě. Neautorizovaný klient nesmí získat firmware.
- Podle [onboardingu](device-onboarding.md) použij jedinou testovací stanici.
  Ověř check-in bez aktualizace, upload kompatibilního obrazu, nabídku jen této
  stanici, délku a SHA-256 přenosu a potvrzení verze po restartu. Bez vhodného
  ESP32 zaznamenej test jako neprovedený. Nepovoluj hromadnou distribuci.
- Ověř přežití výměny kontejneru, výpadek mountu simuluj pouze mimo produkci.
  Sleduj health, chyby 429/5xx, místo a inody, latenci, stav mountů, expiraci TLS,
  audit a stáří poslední ověřené zálohy. Zajisti rotaci a 14denní časovou
  retenci logů na hostu. Výchozí Docker logování omezuje jen velikost.

## 5. Záloha na RUBIK a zkouška obnovy

Naplánuj denní zálohu. Údržbu, zálohu, obnovu a upgrade serializuj společným
zámkem. Vyčkej dokončení ostatních zápisů. Před odstávkou ověř lokální kapacitu.
Zastav aplikaci jen na vytvoření a kontrolu lokální kopie. NFS připoj až po
opětovném spuštění služby. Příklady navazují na shell s funkcí `dc` a `set -euo pipefail`.

### Lokální archiv

```bash
localdir=/srv/ota-backup
id=$(date -u +%Y%m%dT%H%M%SZ)
cid=$(dc ps -q ota-server)
image=$(docker inspect -f '{{.Image}}' "$cid")
volume=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' "$cid")
test "$volume" = ota-prod_ota-data
docker volume inspect "$volume"
job() { docker run --rm --network none --read-only --cap-drop ALL \
  --user 10001:10001 -e PUBLIC_BASE_URL=https://recovery.invalid \
  -e DATA_DIR=/data -e TMPDIR=/scratch \
  --mount "type=bind,src=$localdir/scratch,dst=/scratch" "$@"; }
```

Ověř lokální driver bez síťových voleb a lokální FS pod Mountpoint.
Uchovej image odpovídající záloze pro obnovu. Parametr `--offline` sám zápisy nezastaví.

```bash
dc stop ota-server
test "$(docker inspect -f '{{.State.Status}}' "$cid")" = exited
job --mount "type=volume,src=$volume,dst=/data,readonly" \
  --mount "type=bind,src=$localdir/outgoing,dst=/archives" "$image" \
  offline-backup "/archives/$id" --server-version "$image" --offline
dc up -d --wait ota-server
```

Při chybě během odstávky ihned upozorni obsluhu, zkontroluj zdroj před
restartem a nepoužívej neúplný archiv. Po startu ověř readiness.

### Přenos na RUBIK

Nastav `EXPECTED_NFS` na přesný údaj SOURCE podle ověřené konfigurace NAS.
Připojuj výhradně vyhrazený mountpoint. Ověř celý přenos porovnáním obsahu
před zveřejněním archivu. Při chybě vyvolej alarm, ponech lokální kopii
a opakuj pouze přenos se stejným ID. OTA server zůstává spuštěný.

```bash
backup=/mnt/rubik/ota-backup
as_ota() { setpriv --reuid=10001 --regid=10001 --clear-groups "$@"; }
mount_backup() {
  mount "$backup"
  trap 'umount "$backup"' EXIT
  test "$(findmnt -rn -M "$backup" -o SOURCE)" = "${EXPECTED_NFS:?}"
  findmnt -rn -M "$backup" -o FSTYPE | grep -Ex 'nfs4?'
  as_ota test -d "$backup/archives"
}
(
  mount_backup
  src="$localdir/outgoing/$id"
  dest="$backup/archives"
  as_ota test -s "$src/manifest.json"
  as_ota test ! -e "$dest/$id"
  as_ota rsync -rt --checksum "$src/" "$dest/.$id.partial/"
  as_ota diff -qr "$src" "$dest/.$id.partial"
  as_ota mv -T "$dest/.$id.partial" "$dest/$id"
)
```

Po úspěchu vytvoř na RUBIKu snapshot a replikuj mimo NAS. Nastav retenci
archivů i snapshotů. Lokální archiv uvolni až po ověření kopie na RUBIKu.
Hlídej frontu neodeslaných kopií a volné místo. Při úspěšných denních bězích
počítej se ztrátou až 24 hodin změn. Mimo zálohu denně spouštěj
`dc exec -T ota-server ota-server maintenance run --audit` s definicí dc ve skriptu.
Jakýkoli nenulový kód hlásit, zejména 2 při nálezu auditu.

### Obnova do samostatného lokálního volume

Před předáním a pravidelně poté proveď zkoušku z RUBIKu. Použij funkce výše,
ID dokončeného archivu a odpovídající image. Nový volume musí být prázdný.
Do produkčního volume nikdy neobnovuj přes existující data.

```bash
target="ota-restore-$id-$(date -u +%s)"
if docker volume inspect "$target" >/dev/null 2>&1; then exit 1; fi
docker volume create "$target"
(
  mount_backup
  job --mount "type=volume,src=$target,dst=/data" \
    --mount "type=bind,src=$backup/archives,dst=/archives,readonly" "$image" \
    offline-restore "/archives/$id" --offline
)
job --mount "type=volume,src=$target,dst=/data,readonly" "$image" recovery-verify
```

Zkontroluj integritu, FK, počet stanic, historii, SHA-256 verzí, zneplatnění
relací správce a čas obnovy. Testovací kopii chraň a po kontrole odstraň podle
politiky. Při skutečné obnově před zpřístupněním zkontroluj později odvolané
tokeny a aktivní nasazení podle [postupu obnovy](recovery.md).

## 6. Návrat a předání

Při selhání zablokuj provoz na proxy, zastav zápisy, uchovej vadný stav a logy.
U nové instalace ponech službu vypnutou. Při upgradu nasaď původní image
s ověřenou obnovou odpovídajícího schématu v novém lokálním volume.
Při přepnutí v provozním Compose override nastav `volumes.ota-data.external`
na `true` a `volumes.ota-data.name` na jméno obnoveného volume. Ověř `dc config`,
zahrň override do všech dalších volání dc, aktualizuj očekávaný název volume
v zálohovací úloze a zopakuj přejímku. Neprováděj downgrade schématu ani `down -v`.

Vrať vlastníkovi výsledek **nasazeno / blokováno**, SHA a image ID,
URL, topologii disku a NFS, identifikátor zálohy a snapshotu, výsledky
testů včetně naměřeného RTO, plán údržby, cíle alarmů a otevřené body.
