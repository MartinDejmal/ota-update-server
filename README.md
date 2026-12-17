# OTA Update Server

Server pro distribuci firmware do bateriových a solárních ESP32 zařízení, která se typicky jednou za 15 minut probouzejí z deep sleepu.

Zařízení při probuzení kontaktuje server přes HTTPS, oznámí běžící firmware a získá případný OTA manifest. Server uchovává binárky, přiřazení aktualizací a historii kontaktů i výsledků.

Server má databázové migrace, přihlášení správce, audit a Docker provoz. Správcovské API umožňuje nahrát firmware, registrovat stanici, spravovat její token a přiřadit vydání. Stanice při check-inu získá případnou nabídku, zahájí pokus a stáhne přidělený obraz. Po restartu hlásí výsledek. Server odděleně eviduje průběh přenosu a potvrzení instalace. Podrobnosti popisuje [API v1](docs/api.md).

Soukromé MCP je standardně vypnuté. Po zapnutí lze použít OAuth nebo [statický Bearer token bez IdP](docs/mcp-bearer.md). Viz [aktivace a nouzové vypnutí](docs/mcp-operations.md), [přejímka a pilot s Codexem](docs/mcp-acceptance.md) a [měření zátěže](docs/mcp-load.md).

## Spuštění v Dockeru

Pro nasazení na virtualbin s NASem RUBIK použijte [pokyny pro Soptíka](docs/virtualbin-rubik.md). SQLite v režimu WAL vyžaduje lokální souborový systém.

Nastavte `PUBLIC_BASE_URL` na veřejnou HTTPS adresu instalace a spusťte migraci před serverem.

```bash
export PUBLIC_BASE_URL=https://ota.example.cz
docker compose build
docker compose run --rm ota-server db upgrade
docker compose run --rm -it ota-server admin create
docker compose up --detach --wait
```

Backend je dostupný na localhost portu 8000, volitelně změněném přes `OTA_PORT`. Připojte HTTPS reverzní proxy na tento port. Přihlášení pod `/admin/login` používá cookie Secure a vyžaduje HTTPS. Heslo se zadává interaktivně. Správu přihlašování poskytují také `admin reset-password` a `admin revoke-sessions`.

Data jsou v named volume `ota-data`. Proces běží s UID/GID 10001 a zapisuje pouze do `/data`. Pro bind mount připravte na Linux hostu adresář a přidělte mu toto vlastnictví před startem. Existující nečíslovaná databáze prototypu vyžaduje zálohu a samostatný převod podle [provozní dokumentace](docs/operations.md).

Pro původní databázi prototypu není připravený automatický konvertor. Zastavte její zápisy, zálohujte celé původní volume a zachovejte je pro případný převod dat. Novou instalaci připravte v jiném Compose projektu s novým volume a spusťte migraci na čisté databázi. Převod starých dat vyžaduje samostatně ověřený migrační postup před připojením produkčních zařízení.

`GET /health/live` ověřuje proces, `GET /health/ready` kontroluje schéma i zapisovatelnost storage. Nekompatibilní databáze zabrání startu serveru. Výměna kontejneru zachová data.

## Webová správa

Po přihlášení na `/admin/login` otevřete **Stanice**, **Firmware** nebo **Nasazení**. [Průvodce prvním přiřazením](docs/device-onboarding.md) popisuje registraci, jednorázový token a ověření nabídky. Detail stanice zobrazuje kontakty, přenosy a výsledky v časovém pásmu `DISPLAY_TIMEZONE`. Správa vyžaduje JavaScript.

## HTTPS a provoz

Pro **externí proxy** ponechte základní Compose s portem na `127.0.0.1`.
Na hostiteli lze použít [Caddyfile](deploy/Caddyfile) s proměnnými
`OTA_DOMAIN=ota.example.cz` a `OTA_UPSTREAM=127.0.0.1:8000` v prostředí služby Caddy.
Do `TRUSTED_PROXY_IPS` nastavte jen ověřenou zdrojovou adresu proxy, jak ji vidí kontejner
(při překladu adres obvykle brána Docker sítě). Bez ní používá aplikace pro limity IP přímého klienta.
Nevystavujte backend na veřejném rozhraní.

Pro **Caddy v Dockeru** spusťte následující variantu od začátku instalace.
Nasměrujte DNS A a případně AAAA na hostitele, povolte příchozí TCP 80 a 443
a odchozí přístup Caddy k certifikační autoritě. Použijte Compose s podporou `!reset`.
Soubor [compose.caddy.yaml](compose.caddy.yaml) odebere publikování portu backendu.
Ve vnitřní síti je důvěryhodná jen IP Caddy.

```bash
export OTA_DOMAIN=ota.example.cz
export PUBLIC_BASE_URL="https://$OTA_DOMAIN"
export COMPOSE_FILE=compose.yaml:compose.caddy.yaml
docker compose config --quiet
docker compose build ota-server
docker compose run --rm ota-server db upgrade
docker compose run --rm -it ota-server admin create
docker compose up -d --wait
curl --fail "$PUBLIC_BASE_URL/health/ready"
```

Příklad je pro POSIX shell. Zachovejte stejné prostředí při dalších příkazech.
Po vystavení certifikátu musí kontrola vrátit 200 bez vypnutí ověření TLS.
Ověřte přihlášení na `/admin/login`, první [kontakt stanice](docs/device-onboarding.md)
a přes `docker compose ps` ověřte, že port 8000 není publikovaný.
Pokud se rozsah sítě překrývá s jinou sítí, změňte společně
`OTA_BACKEND_SUBNET`, `OTA_CADDY_IP` a `OTA_SERVER_IP` na volný rozsah a dvě různé adresy v něm.

Před upgradem zastavte aplikaci i údržbu a zálohujte celé původní volume.
Při přechodu z etapy 5 nejprve uchovejte kopii původního volume i image pro návrat.
Původní image ještě nemá CLI zálohy etapy 6. Na pracovní kopii spusťte novým image
`docker compose run --rm ota-server db upgrade` a následně
`docker compose run --rm ota-server maintenance audit`.
Migrace `0005_maintenance` přidává zámek údržby, stav integrity vydání a indexy.
Existujícího správce znovu nezakládejte.

- [Provoz a limity](docs/operations.md) · [Retence a audit](docs/maintenance.md)
- [Offline záloha a obnova](docs/recovery.md) · [Protokol zkoušky](docs/stage6-validation.md)

## Lokální vývoj a kontroly

Projekt používá Python 3.12.12 a uv 0.13.15. Závislosti jsou připnuté v `uv.lock`.

```bash
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run mypy app
uv run playwright install chromium
uv run pytest
bash tests/smoke-compose.sh
bash tests/smoke-operations.sh
```

Prohlížečový test spouští dočasný server na loopbacku. S nainstalovaným Chrome můžete místo instalace Chromia nastavit `OTA_BROWSER_CHANNEL=chrome`. Bez dostupného prohlížeče se tento test lokálně přeskočí, v CI je povinný.

Pro lokální server nastavte `DATA_DIR` a `PUBLIC_BASE_URL`, potom spusťte `uv run ota-server db upgrade` a `uv run ota-server serve --host 127.0.0.1`. Testovací sada používá izolované adresáře. Compose smoke test vytváří vlastní projekt a po ověření maže pouze jeho dočasné kontejnery a volume.

## Dokumentace

| Dokument | Obsah |
| --- | --- |
| [Architektura a rozsah](docs/architecture.md) | Komponenty, rozhodování, bezpečnost, administrace |
| [MCP pro agenty](docs/mcp-read.md) | Volitelné čtení, oprávnění OAuth, konfigurace klienta a test přes TLS |
| [Návrhy změn přes MCP](docs/mcp-proposals.md) | Založení stanice a odvolání tokenu po schválení správcem |
| [Vydání přes MCP](docs/mcp-releases.md) | Předání binárky z CI, schválení importu, poznámky a vyřazení z distribuce |
| [Nasazení přes MCP](docs/mcp-deployments.md) | Kontrola kompatibility, přiřazení, zrušení, řízené opakování a potvrzení instalace |
| [API v1](docs/api.md) | Požadavky, odpovědi, autentizace, idempotence a chyby |
| [Data a OTA stavy](docs/data-and-states.md) | Datový model, historie, pokusy, potvrzení a rollback |
| [Docker a provoz](docs/operations.md) | Volume, konfigurace, zálohy, obnova a údržba |
| [Integrace ESP32](docs/esp32.md) | Klientský cyklus, NVS, kontrola energie a bootu |
| [Přidání zařízení](docs/device-onboarding.md) | Registrace, token, simulace, nahrání firmware a ověření nabídky |
| [Zadání pro vývojáře firmware](docs/platformio-client.md) | PlatformIO, SEN66 MQTT, T-Display, testy a podmínky aktivace |
| [Plán implementace a akceptace](docs/implementation-plan.md) | Etapy, struktura aplikace a ověřovací scénáře |

## Základní rozhodnutí

- Python, FastAPI, Pydantic, SQLAlchemy a Alembic; webová administrace přes Jinja2.
- Jedna instance aplikace, jeden worker, SQLite na lokálním persistentním volume.
- Binárky jako neměnné soubory adresované SHA-256 mimo Docker image.
- Explicitní přiřazení vydání konkrétnímu zařízení; upload sám aktualizaci nespouští.
- Samostatný OTA check-in vedle existující služby pro měření.
- Vlastní token každého zařízení a oddělené přihlášení správce.
- Úspěch pouze po explicitním potvrzení zařízení; download ani změna pozorované verze samy nestačí.

Technologické verze se při implementaci zafixují v lockfile a image. Dokumentace je smlouvou zamýšleného chování; runtime OpenAPI a testy s ní musí zůstat v souladu.
