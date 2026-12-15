# Soptík · OTA server na virtualbin a RUBIKu

Zadání pro InfraOps. Nasazuj jednu instanci Docker Compose, jeden worker.
Výchozí revize po PR #35 je `d7d45be8e4e387d5d0ae5397e54e60cfcca1b3ea`,
schéma `0005_maintenance`. Pracuj v samostatném projektu `ota-prod`.
Nesahej na jiné stacky, stávající exporty ani přiřazení aktualizací zařízením.

## 1. Rozhodnutí před nasazením

Požadavek je uchovávat data na vyhrazeném ZFS datasetu na RUBIKu přes NFS.
**Přímé připojení exportu do /data je pro tuto verzi nepřípustné.**
[Migrace](../app/db/__init__.py) nastavuje WAL pro `/data/ota.sqlite`.
[SQLite WAL nepodporuje síťový souborový systém](https://sqlite.org/wal.html#overview).
Ani jeden worker to nemění. Nepřipojuj zvlášť `/data/firmware` a `/data/tmp`.
[Publikace](../app/firmware/artifacts.py) používá `os.link` mezi oběma adresáři
a přes hranici mountů selže. Neměň journal mode ani nevypínej zámky.

- **Živá data na RUBIKu** lze zachovat, pokud je virtualbin VM a její hypervizor
  již podporuje NFS datastore pro virtuální disky. Ověř podporu u správce
  virtualizace, včetně flush, výhradního přístupu jedné VM a chování při výpadku NAS.
  Vyhraď na exportu virtuální disk přes hypervizor. Uvnitř VM má Linux vidět
  blokové zařízení s ext4/XFS. Připoj ho podle UUID na `/srv/ota-live`.
  NFS klientem pro disk je hypervizor. Nepoužívej ručně vytvořený loop soubor na NFS.
  Neformátuj existující disk. Před startem Docker služby zajisti dostupnost
  správného mountu i po restartu. Pro zálohy použij samostatný export mimo disk VM.
- **Pokud má NFS připojovat přímo virtualbin**, tento release podporuje
  lokální ext4/XFS pro živá data a celé offline zálohy na RUBIKu.
  To mění umístění živých dat. Použij jen po odsouhlasení vlastníkem.
  Při požadavku na živé soubory v NFS exportu zastav produkční nasazení
  a vrať požadavek na změnu aplikace (oddělení SQLite a společného úložiště
  stagingu a binárek včetně úprav obnovy a testů nad NFS).

Než začneš, zapiš zvolenou variantu, kdo ji schválil, skutečný FQDN, IP proxy,
IP klienta NFS, název datasetu, cestu exportu, kapacitu, okno odstávky, RPO a RTO.
Názvy cest níže jsou návrh. Všechny příklady předpokládají Bash na Linuxu.
Neznámé hodnoty zjisti z inventáře. Bez ověření nespouštěj produkční provoz.

## 2. RUBIK a virtualbin

- Na RUBIKu připrav vyhrazený dataset podle místní konvence. Nastav kvótu,
  rezervu na snapshoty, kompresi podle politiky NAS, `sync=standard` nebo přísnější.
  Použij NFSv4 přes důvěryhodnou privátní síť. Povol RW pouze příslušnému klientovi,
  zachovej root squash, zakaž anonymní přístup. Export datastore VM nesdílej
  s kontejnerem. Zajisti šifrování citlivých dat a druhou kopii mimo RUBIK.
- Export pro zálohy připoj na hostiteli do `/mnt/rubik/ota-backup`
  přes persistentní mount (`rw,hard,_netdev,nosuid,nodev,noexec`).
  Na NAS připrav podadresář `archives` s právy 0700 pro UID/GID 10001.
  Ověř mapování identit zápisem, čtením a smazáním vlastního testovacího souboru
  pod stejným UID z kontejneru. Neprováděj rekurzivní chown ani chmod 777.
- Ověř `findmnt -T /srv/ota-live`, UUID, typ FS a místo. Teprve na správném
  disku vytvoř prázdné adresáře `/srv/ota-live/data` a `/srv/ota-live/scratch`
  s vlastníkem 10001:10001 a režimem 0700. Scratch musí pojmout celou kopii.
  Adresář data nesmí existovat pod odpojeným mountem. Při chybě mountu
  nesmí dojít k založení druhé databáze. Pro samostatný disk řiď start stacku
  přes systemd s RequiresMountsFor a kontrolou UUID, bez automatického restartu
  kontejneru mimo tuto kontrolu. Nerestartuj Docker ostatním službám.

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

Důvěřuj pouze ověřené adrese proxy viděné kontejnerem. Do
`/etc/ota/compose.production.yaml` ulož následující override. Compose slučuje
volumes podle cílové cesty. Ověř výsledný jediný mount na /data.

```yaml
services:
  ota-server:
    restart: "no"
    volumes:
      - type: bind
        source: /srv/ota-live/data
        target: /data
        bind:
          create_host_path: false
```

```bash
set -euo pipefail
cd /opt/ota-server
test "$(git rev-parse HEAD)" = d7d45be8e4e387d5d0ae5397e54e60cfcca1b3ea
test -z "$(git status --porcelain)"
dc() { docker compose -p ota-prod --env-file /etc/ota/production.env \
  -f compose.yaml -f /etc/ota/compose.production.yaml "$@"; }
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
cookies ani tokeny. Pro následný provoz nastav dohled systemd nad životním cyklem
služby včetně restartu po pádu a ověř řízený reboot v dohodnutém okně.
Samotné `dc up -d` nezajišťuje dohled.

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

Naplánuj denní okno s krátkou odstávkou podle změřené doby kopírování.
Údržbu, zálohu a upgrade serializuj společným zámkem. Před odstávkou ověř
přesný NFS zdroj, dostupnost zápisu, volnou kapacitu a scratch. Při výpadku
záložního exportu nezastavuj zdravou aplikaci, vyvolej alarm.
Příklad navazuje na shell s funkcí dc. Nastav `EXPECTED_NFS` na přesný údaj
SOURCE z ověřené konfigurace NAS. Přepni systemd dohled do režimu údržby,
pozastav timery a vyčkej dokončení ostatních zápisů.

```bash
backup=/mnt/rubik/ota-backup
test "$(findmnt -rn -M "$backup" -o SOURCE)" = "${EXPECTED_NFS:?}"
findmnt -rn -M "$backup" -o FSTYPE | grep -Ex 'nfs4?'
test -d "$backup/archives"
id=$(date -u +%Y%m%dT%H%M%SZ)
image=$(docker inspect -f '{{.Image}}' "$(dc ps -q ota-server)")
job() { docker run --rm --network none --read-only --cap-drop ALL \
  --user 10001:10001 -e PUBLIC_BASE_URL=https://recovery.invalid \
  -e DATA_DIR=/data -e TMPDIR=/scratch \
  --mount type=bind,src=/srv/ota-live/scratch,dst=/scratch "$@"; }
job --mount "type=bind,src=$backup/archives,dst=/archives" \
  --entrypoint python "$image" -c 'import tempfile; f=tempfile.NamedTemporaryFile(dir="/archives"); f.write(b"ok"); f.seek(0); assert f.read()==b"ok"; f.close()'
dc stop ota-server
test -z "$(dc ps --status running -q ota-server)"
job --mount type=bind,src=/srv/ota-live/data,dst=/data,readonly \
  --mount "type=bind,src=$backup/archives,dst=/archives" "$image" \
  offline-backup "/archives/$id" --server-version "$image" --offline
dc up -d --wait ota-server
```

Po úspěchu obnov dohled a timery. Při chybě během odstávky ihned upozorni
obsluhu, nepoužívej neúplný archiv a před restartem zkontroluj zdroj.
Na RUBIKu po úspěchu vytvoř ZFS snapshot a replikuj mimo NAS. Snapshot
živého VM disku sám o sobě nenahrazuje ověřený archiv. Retenci nastav podle
dohodnutého RPO, denní interval znamená možnou ztrátu až 24 hodin při úspěšných bězích.
Denně mimo zálohu plánuj `dc exec -T ota-server ota-server maintenance run --audit`
s definicí dc ve skriptu. Jakýkoli nenulový kód hlásit, zejména 2 při nálezu auditu.

Před předáním a pravidelně poté obnov kopii do nového prázdného adresáře na
lokálním FS. Použij stejné image ID, funkci job, backup a id jako výše.
Scratch nesdílej se souběžnou úlohou. Následující příkazy vyžadují práva k chown.

```bash
target=$(mktemp -d /srv/ota-live/drill.XXXXXXXX)
chown 10001:10001 "$target"
job --mount "type=bind,src=$target,dst=/data" \
  --mount "type=bind,src=$backup/archives,dst=/archives,readonly" "$image" \
  offline-restore "/archives/$id" --offline
job --mount "type=bind,src=$target,dst=/data,readonly" "$image" recovery-verify
```

Zkontroluj integritu, FK, počet stanic, historii, SHA-256 verzí, zneplatnění
relací správce a čas obnovy. Testovací kopii chraň a po kontrole odstraň podle
politiky. Při skutečné obnově před zpřístupněním zkontroluj později odvolané
tokeny a aktivní nasazení podle [postupu obnovy](recovery.md).

## 6. Návrat a předání

Při selhání zablokuj provoz na proxy, zastav zápisy, uchovej vadný stav a logy.
U nové instalace ponech službu vypnutou. Při upgradu nasaď původní image
s ověřenou obnovou odpovídajícího schématu v jiném adresáři, uprav zdroj bind
mountu a zopakuj přejímku. Neprováděj downgrade schématu ani `down -v`.

Vrať vlastníkovi výsledek **nasazeno / blokováno**, SHA a image ID,
URL, topologii disku a NFS, identifikátor zálohy a snapshotu, výsledky
testů včetně naměřeného RTO, plán údržby, cíle alarmů a otevřené body.
