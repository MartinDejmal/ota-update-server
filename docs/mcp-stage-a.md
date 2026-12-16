# MCP A · Ověření klienta a rozhraní služeb

Výsledek [#39](https://github.com/MartinDejmal/ota-update-server/issues/39) k 16. 12. 2026.
Etapa A mění vnitřní rozhraní. V OTA aplikaci nepřibyla síťová cesta, OAuth
konfigurace, migrace ani závislost na MCP. [Návrh etap B až F](mcp-implementation.md)
popisuje další práci.

## Matice kompatibility

Pro pilot byl zvolen místní Codex CLI. Ověření proběhlo mimo OTA aplikaci
v dočasném adresáři s vlastním CODEX_HOME, testovací CA a Uvicornem
na náhodném portu 127.0.0.1. Klienti ověřovali certifikát. Jediný nástroj
`ota_probe` vracel konstantní text `probe-ok`. Neměl přístup k datům OTA.

| Předmět | Výsledek | Co ověřit v B až F |
|---|---|---|
| Python SDK `mcp==2.3.0` | Python 3.12.12, FastAPI 0.168.0, Starlette 1.10.0, Pydantic 2.14.4, Uvicorn 0.57.0 a HTTPX 0.29.0 fungovaly v dočasném prostředí. SDK klient použil revizi 2026-07-28, server/discover, tools/list a tools/call přes HTTPS. | Při přidání SDK ověř znovu řešení závislostí a zamkni uv.lock. API v2 používá MCPServer, starý import FastMCP v této verzi selhal. |
| Codex CLI 0.177.3 | Přes app-server proběhlo initialize s 2025-06-18, notifications/initialized, tools/list a tools/call. Výsledek obsahoval text, structuredContent a isError=false. | Zachovej kompatibilitu s oběma pozorovanými revizemi. Další klienty ověř samostatně. |
| Síť a TLS | Oba klienti prošli přes lokální HTTPS /mcp bez přesměrování. | Privátní DNS, routování z prostředí agenta, certifikační řetězec, pravidla proxy a odchozí přístup k IdP/JWKS na virtualbin nebyly ověřeny. |
| OAuth | Samostatná lokální maketa vrátila 401 s Bearer challenge. Codex načetl metadata resource a autorizačního serveru, provedl dynamickou registraci a připravil autorizační URL s code, PKCE S256, client_id, resource a ota:devices:read. Test skončil před přihlášením. | Zvol podporovanou registraci u skutečného IdP. Ověř souhlas, callback, výměnu kódu, obnovení tokenu a dostupnost po expiraci. Bez DCR v této maketě automatická registrace selhala. |
| Identita | Místní syntetický token RS256 ověřený PyJWT 2.15.1 rozlišil sub a client_id. Jiná audience byla odmítnuta. | Potvrď jména claimů a mapování klienta u konkrétního poskytovatele, vazbu na issuer, pravidla scopes a rotaci klíčů. Nepovažuj lokální test za ověření produkční identity. |
| Artefakt | Lokální producent zapsal 16 KiB testovacích dat, přejmenoval soubor ve stejném adresáři na jméno podle UUID a po předání souhlasily délka a SHA-256. | Vybrat producenta a ověřit skutečnou cestu CI → virtualbin, oddělená oprávnění a read-only mount. V D ověřit skutečný formát ESP a souběh s ručním uploadem. |

### Jak zopakovat průzkum

1. V izolovaném checkoutu použij `uv run --locked --with mcp==2.3.0 --with trustme==1.2.1 python`.
   [SDK](https://github.com/modelcontextprotocol/python-sdk) načti přes
   `from mcp.server.mcpserver import MCPServer`. Zaregistruj pomocí `@server.tool()`
   funkci `ota_probe() -> str` s výše uvedenou odpovědí. Zavolej
   `server.streamable_http_app(json_response=True, stateless_http=True)`.
   Testovací FastAPI aplikace připojila tuto aplikaci na kořen a ve vlastním
   lifespan otevřela její `router.lifespan_context`. V B vyhraď přesnou
   cestu /mcp a otestuj kolize cest a shutdown.
2. Vystav pouze loopback testovacího procesu s dočasnou CA a certifikátem
   pro 127.0.0.1. V testovacím prostředí nastav SSL_CERT_FILE a CODEX_CA_CERTIFICATE
   na PEM této CA. Pomocí `async with mcp.Client(url) as client` proveď
   `await client.list_tools()` a `await client.call_tool("ota_probe", {})`.
3. V prázdném CODEX_HOME nastav v config.toml sekci `[mcp_servers.pilot]`
   s url dočasného HTTPS endpointu. Přes JSON-RPC procesu `codex app-server`
   spusť initialize, initialized, mcpServerStatus/list, thread/start s ephemeral=true
   a mcpServer/tool/call s ID vlákna, serverem pilot a nástrojem ota_probe.
   Sleduj pouze metody, revize, výsledek a HTTP status. Není potřeba posílat modelu prompt.
4. Pro oddělenou zkoušku [OAuth discovery](https://modelcontextprotocol.io/specification/latest/basic/authorization)
   použij lokální testovací issuer, metadata a registraci vracející testovací client_id.
   Spusť `codex mcp login pilot --no-browser --scopes ota:devices:read`.
   Parametr resource přišel z discovery. Při dodatečném nastavení oauth_resource
   se ve zkušební URL objevil dvakrát. Ověř hodnoty bez ukládání celé URL nebo tajemství.
   Po zkoušce ukonči procesy a odstraň dočasné prostředí. Viz také
   [konfigurace Codex MCP](https://developers.openai.com/codex/mcp/).

## Hranice pro další etapy

[Actor a write_transaction](../app/services/__init__.py) sjednocují auditní identitu
a vlastnictví zápisu. Autentizovaný adaptér určuje aktéra. Web používá
[require_admin a admin_actor](../app/security/admin.py). Actor.name je ověřené
označení pro audit, samo o sobě neuděluje oprávnění. Budoucí adaptér musí
vynutit scopes a omezení objektů před dotazem i ve filtrech. Nikdy neber
identitu z argumentů nástroje.

| Etapa | Služby a odpovědnost volajícího |
|---|---|
| B | [devices](../app/services/devices.py), [history](../app/services/history.py), [overview](../app/services/overview.py), [catalog](../app/services/catalog.py) a [deployments](../app/services/deployments.py) přijímají Session. Předej čas z hodin aplikace, nastavení a adresář binárek podle signatury. Pro čtení otevři vlastní čistou session, bez předchozích čekajících změn. Před publikací nástrojů přidej omezení rozsahu a filtraci DTO. |
| C | Otevři jeden `with write_transaction(database) as db` pro přechod návrhu, změnu a audit. Služby samy necommitují. Při výjimce se vrátí celá DB operace. Současné create_device a rotate_token vracejí tajemství pro web. Pro MCP přidej zvláštní vytvoření neaktivní stanice bez tokenu a autorizované schválení. |
| D | [prepare_release](../app/services/upload.py) dostává uzavřený staging soubor a skutečný hash a velikost vypočtené příjemcem. Ověř vstup, spočítej je v adaptéru a před publikací porovnej s očekáváním. Připravenou binárku registruj přes register_release pod zámkem po opětovné autorizaci. Rollback DB neodstraní již publikovanou binárku. Platí postup [auditu](maintenance.md). |
| E | assignment_check a release_eligibility zajišťují společná pravidla. Vytvoření, zrušení a retry volej uvnitř společné transakce. deployment_detail pouze pozoruje uložený stav a retry_status. timeout_due označuje překročený limit otevřeného pokusu konkrétního nasazení k observed_at. HTTP detail před čtením nadále volá expire_attempts v zápisové transakci a interní pole nevystavuje. |

## Kontrola regrese

Výchozí main `29f7eb3` prošel 179 testy. Po změně prošlo lokálně 192 testů
včetně browser testů s Chrome. Oba běhy použily Windows, Python 3.12.12,
SQLite 3.50.4, SQLAlchemy 2.1.10, Alembic 1.20.1, pytest 9.2.0 a Playwright
1.66.0. Úplný seznam verzí aplikačních závislostí je v nezměněném [uv.lock](../uv.lock).

Porovnání OpenAPI obou verzí bylo shodné pro všech 20 cest i schémata.
Na fixture z test_deployments se shodovalo 13 odpovědí podle statusu a JSON
po normalizaci UUID a časů. Zahrnovaly seznamy, detaily, přehled, historii,
kompatibilitu, chybějící CSRF, založení, konflikt a zrušení nasazení.
Shodovaly se i trojice aktér, akce a typ objektu v auditu.
[Regresní test](../tests/test_deployments.py) porovnává obsah všech tabulek
před i po commitu čistého čtení a následně kontroluje expiraci přes HTTP.
Oba Docker Compose scénáře prošly na izolovaných svazcích.
