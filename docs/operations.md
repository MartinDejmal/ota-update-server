# Docker a provoz

## Cílové nasazení

Jedna instance Linux kontejneru, jeden Uvicorn worker, lokální persistentní volume pro SQLite i binárky. TLS ukončuje existující proxy nebo samostatný Caddy kontejner. Přímý backendový port není dostupný z internetu. CPU architektura hostitele se zohlední při sestavení image; ARM64 i AMD64 se ověří až v implementační CI.

Etapa 1 dodává [Compose](../compose.yaml), [Dockerfile](../Dockerfile) a příkazy pro migrace, přihlášení správce, provoz a kontrolu připravenosti. Níže je přehled bezpečnostního nastavení. Aktuální spustitelná konfigurace je v compose.yaml a příkazy prvního spuštění v README. Distribuci a správu zařízení popisuje [API](api.md).

```yaml
services:
  ota-server:
    build: .
    command: ["serve", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
    init: true
    restart: unless-stopped
    user: "10001:10001"
    read_only: true
    tmpfs:
      - /tmp:rw,noexec,nosuid,size=64m
    environment:
      PUBLIC_BASE_URL: https://ota.example.cz
      DATA_DIR: /data
      DISPLAY_TIMEZONE: Europe/Prague
      CHECKIN_RETENTION_DAYS: "90"
      MAX_FIRMWARE_BYTES: "8388608"
    volumes:
      - ota-data:/data
    ports:
      - "127.0.0.1:8000:8000"
    cap_drop: [ALL]
    security_opt:
      - no-new-privileges:true
    stop_grace_period: 30s
    healthcheck:
      test: ["CMD", "ota-server", "healthcheck", "--url", "http://127.0.0.1:8000/health/ready"]
      interval: 30s
      timeout: 5s
      retries: 3
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"

volumes:
  ota-data:
```

Tento příklad používá proxy běžící na hostiteli, která forwarduje na localhost:8000. Proxy v kontejneru se místo toho spojí přes privátní Docker síť na `ota-server:8000`; `ports` backendu se vynechá. HTTP bez TLS je přípustné jen uvnitř tohoto spojení, nikoli pro ESP32 přes internet.

Dockerfile připraví prázdný `/data` s UID/GID 10001 a deklarovanými podadresáři. Při prvním vytvoření named volume se ověří práva; existující/bind volume musí správce připravit před startem. Proces práva neopravuje jako root. `/data/tmp` leží na stejném filesystemu jako `firmware`, aby publikování uploadu používalo atomické vytvoření pevného odkazu.

## Konfigurace

| Parametr | Výchozí / požadavek |
| --- | --- |
| `PUBLIC_BASE_URL` | Povinná absolutní HTTPS URL, bez uživatelských dat a query |
| `DATA_DIR` | `/data`; pouze lokální disk pro SQLite WAL |
| `DISPLAY_TIMEZONE` | `Europe/Prague`, IANA timezone |
| `MAX_FIRMWARE_BYTES` | 8 MiB; nezávisle se kontroluje skutečný OTA slot klienta |
| `CHECKIN_RETENTION_DAYS` | 90 |
| `OFFER_TTL_SECONDS` | 600 |
| `ATTEMPT_IDLE_TIMEOUT_SECONDS` | 1800 |
| `RETRY_BACKOFF_SECONDS` | 21600 |
| `MAX_ATTEMPTS_PER_GENERATION` | 3 |
| `TRUSTED_PROXY_IPS` | Prázdné; explicitní IP/CIDR proxy, ne `*` |
| `MAX_CONCURRENT_DOWNLOADS` | 4; po překročení 429 + Retry-After |
| `MAX_CONCURRENT_UPLOADS` | 1 |
| `REQUEST_RATE_LIMIT` | 600 požadavků z jedné IP za okno |
| `CHECKIN_RATE_LIMIT` | 120 kontaktů z jedné IP za okno |
| `REQUEST_RATE_WINDOW_SECONDS` | 60 sekund od prvního požadavku dané IP v kategorii |
| `MAX_RATE_LIMIT_CLIENTS` | 10 000 IP na kategorii |

Nastavení musí být validované při startu; chybné hodnoty znamenají ukončení procesu. Device tokeny a heslo správce se nedávají do image ani repozitáře. Ukládají se do DB jen v hashované podobě. Pro bootstrap správce slouží interaktivní `ota-server admin create`; reset session a hesla má vlastní CLI s auditem. Session cookie je náhodný neprůhledný token, jehož digest je uložen v DB.

## První spuštění a migrace

1. Sestavit připnutý image z lockfile; připravit volume a reverzní proxy s DNS/TLS.
2. Při zastavené aplikaci spustit `ota-server db upgrade` jako jednorázový kontejner nad stejným volume.
3. Interaktivně založit správce a spustit službu; ověřit live/ready a HTTPS z klientské sítě.
4. Registrovat testovací zařízení, bezpečně mu předat token a ověřit první check-in.
5. Nahrát podepsané testovací vydání, zkontrolovat metadata a přiřadit ho jen testovacímu zařízení.
6. Ověřit potvrzený výsledek, restart serveru a zachování historie.

`serve` nedělá automatické migrace; při nesouladu schématu odmítne start s jasnou chybou. Aktualizace serveru probíhá po záloze a zastavení služby. Návrat starého image je dovolen jen se slučitelným schématem; jinak je nutné obnovit zálohu. Chyba OTA serveru nesmí blokovat odesílání měření ze stanice.

## Zálohování a obnova

Zálohuje se DB, všechny referencované binárky a manifest zálohy obsahující verzi schématu/serveru a hashe. Certifikáty proxy se zálohují jejím postupem. Záloha DB obsahuje hashe tokenů a session, proto má omezený přístup a šifrované úložiště.

MVP postup je denní konzistentní offline záloha: zastavit aplikaci i CLI údržbu, zkopírovat celý `/data` včetně případných `-wal`/`-shm` souborů a ověřit kopii DB i hashe binárek. Neprovádět prosté kopírování samotného živého `ota.sqlite`. Pro pozdější online zálohy použít SQLite Backup API a neměnné artefakty podle snapshotu DB. [SQLite Backup API](https://www.sqlite.org/backup.html)

Obnova se nejprve provede do odděleného volume bez kontaktu produkčních zařízení. Ověří se schéma, `PRAGMA integrity_check`, existence a hash každého referencovaného artefaktu, přihlášení a čtení historie. Teprve pak se přepne provoz. Po obnově se zneplatní správcovské session. Starší snapshot může ztratit historii či znovu nabídnout starý záměr; před připojením klientů správce zkontroluje aktivní přiřazení. ESP32 kontrola běžícího hashe a lokální blacklist dále brání zbytečnému či chybnému přeflashování.

## Údržba a pozorovatelnost

Od etapy 4 lze přes `docker compose run --rm ota-server expire-attempts` uzavřít neaktivní pokusy jako `unknown` i bez dalšího kontaktu. Příkaz zpracovává nejvýše 100 pokusů v jedné transakci. Stejnou kontrolu provádí server při novém check-inu, práci s pokusem a načtení detailu přiřazení. Pozdní výsledek zůstává přípustný.

Compose předává `ATTEMPT_IDLE_TIMEOUT_SECONDS` (1800), `RETRY_BACKOFF_SECONDS` (21600), `MAX_ATTEMPTS_PER_GENERATION` (3) a `MAX_CONCURRENT_DOWNLOADS` (4). Backoff se počítá od přijetí přechodné chyby. Počet nabídek ani opakovaných přenosů limit startů nečerpá. Postup odblokování popisuje [správcovské API](api.md#odblokování-pokusu).

Podrobné postupy popisují [údržba](maintenance.md), [obnova](recovery.md)
a [zkouška v Dockeru](stage6-validation.md).

### Proxy a limity

Použijte [příklad nasazení](../README.md#https-a-provoz). Caddy předává Host
a standardní X-Forwarded-For, X-Forwarded-Host a X-Forwarded-Proto.
Vstupní Forwarded se zahodí. Caddyfile vypíná přesměrování HTTP,
nepoužívá encode a odstraňuje Accept-Encoding před cestou k backendu.
Pro externí proxy nastavte stejné chování, bez cache a úprav firmware.
Přímé klienty nepřidávejte do důvěryhodných sítí.

Jediný worker vede oddělená časová okna pro check-in, zdravotní kontroly
a ostatní provoz. Kontroly zdraví mají vlastní čítač s limitem REQUEST_RATE_LIMIT.
Při naplnění tabulky čeká nová IP na nejbližší expiraci. Čítače se po restartu
vynulují. Za společným NAT počítejte se součtem provozu stanic.
Při překročení limitu klient obdrží 429 a Retry-After v sekundách.
Přenosy a uploady mají navíc vlastní limity souběhu. Přerušený přenos
uvolní kapacitu, záznam přenosu sám nemění výsledek instalace.

### Logy a přehled

Aplikace zapisuje na stdout JSON s časem UTC, trace ID, metodou,
šablonou cesty, stavem a latencí v ms. Dostupná ověřená ID se přidávají
samostatně. Před směrováním nebo při neznámé cestě se použije
`<unmatched>`. Klient dostává `X-Trace-ID`. Nezapisují se těla, query, cookies
ani Authorization. Uvicorn nemá samostatný přístupový log.
Příklad Caddy vypíná přístupové i provozní výpisy s nezpracovanými požadavky.
Při potížích ověřte konfiguraci pomocí `docker compose exec caddy caddy validate --config /etc/caddy/Caddyfile`
a sledujte HTTPS readiness zvenčí. Nezapínejte ladicí výpisy s reálnými tokeny.

Compose rotuje nejvýše tři soubory po 10 MB pro každou službu. Jde o limit
objemu. Pro časovou retenci 14 dní předejte JSON do spravovaného úložiště
s expirací 14 dní a zajistěte i úklid místní kopie. Na vyhrazeném Linux hostu
se systemd lze pro obě služby v Compose nahradit celou sekci logging nastavením
`logging: {driver: journald}` a v `/etc/systemd/journald.conf.d/ota.conf` nastavit
následující hodnoty. Tato změna platí pro celý systémový žurnál.

```ini
[Journal]
MaxRetentionSec=14day
MaxFileSec=1day
SystemMaxUse=300M
```

Po aplikaci nastavení žurnálu a znovuvytvoření kontejnerů ověřte skutečný
ovladač a rotaci na hostiteli. Přístup k logům omezte na provozní tým.

Přehled stanic zobrazuje počty ze správcovského `GET /api/v1/admin/overview`.
Offline znamená více než 60 minut od posledního kontaktu. Stanice bez prvního
kontaktu se do počtu nezahrnují. Počty stavů unknown, failed a rolled_back
zahrnují celou historii pokusů. Nedostupná vydání zahrnují soubory s chybou
posledního auditu a bez aktuálního přístupu, záměrně stažená vydání se vynechávají.

Při plném disku, DB lock timeoutu či nedostupném artefaktu server nevrací úspěch bez uloženého stavu. Vrací 503, loguje důvod a chrání stávající binárky. Nedostupnost jednoho souboru blokuje pouze jeho vydání. Readiness nekontroluje hashe všech souborů při každém volání; to dělá explicitní integrity audit.

## Zdroje

- [Docker: persistentní volumes](https://docs.docker.com/engine/storage/volumes/).
- [SQLite: WAL a omezení filesystemu](https://www.sqlite.org/wal.html).
- [FastAPI: Docker deployment](https://fastapi.tiangolo.com/deployment/docker/).
