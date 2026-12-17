# MCP F · Přejímka a pilot jediné SEN66

[Issue #44](https://github.com/MartinDejmal/ota-update-server/issues/44) navazuje na
[implementační zadání](mcp-implementation.md). Stav k 16. 12. 2026 je lokální přejímka
se skutečnými klienty a simulovaným ESP32. Produkční zařízení zůstává k ověření.

## Opakování v čistém checkoutu

Použij Python 3.12, uv, Docker Compose s podporou !override, Bash a pro volitelný
test Codex CLI v PATH. Pro testovací síť ponech volný rozsah 172.29.106.0/28.

```bash
uv sync --locked
uv run playwright install chromium
uv run ruff check .
uv run ruff format --check .
uv run mypy app
uv run pytest
OTA_TEST_CODEX=1 uv run pytest -qs tests/test_mcp_gateway.py::test_tls_client
bash tests/smoke-compose.sh
bash tests/smoke-operations.sh
bash tests/smoke-mcp.sh
```

[Lokální TLS test](../tests/test_mcp_gateway.py) běžel s Pythonem 3.12.12,
MCP SDK 2.3.0, PyJWT 2.15.1, Codex CLI 0.177.3 a Playwrightem
s `OTA_BROWSER_CHANNEL=chrome`. Anonymizovaný výpis uvádí vyjednané revize.

```text
SDK MCP ['2026-07-28'] 9 read calls OK
ota_device_create pending -> web approval -> applied
ota_release_import pending -> web approval -> applied
ota_deployment_create pending -> web approval -> applied
Codex MCP ['2025-06-18'] SHA-256 OK, image_verified -> confirmed, history OK
```

Test volá nástroje přes skutečný `codex app-server` s dočasným profilem a CA
bez odeslání promptu modelu. Režim read nezpřístupňuje vytvoření stanice,
v propose chybí oprávnění ke stažení vydání z distribuce. Správce v prohlížeči
schvaluje jednotlivé návrhy a vydává token stanice. Samotné ověření obrazu
nesmí nastavit čas potvrzení. Ten se objeví až po hlášení nového startu.
Ve Windows test nahrazuje detekci read-only mountu. V Dockeru se ověřuje reálný mount.

[Compose scénář](../tests/smoke-mcp.sh) v CI používá [SDK sondu](../tests/mcp_probe.py),
dočasnou CA, izolované svazky, zkušební JWKS a syntetické bajty. Pokrývá migraci
naplněné 0005, off → read → propose, přístup z cizí sítě, podvržené hlavičky,
varianty cest, chybný OAuth, izolaci objektů, opakování požadavků, schvalování,
přenos a potvrzení i zrušení druhého nasazení před kontaktem. Dále testuje
audit, studený výpadek JWKS, offline obnovu, vypnutí a hledání testovacích
tajemství v logách. Kontrola známých hodnot nepokrývá externí sběrače logů.
CI nevyžaduje Codex CLI. [Zátěžový experiment](mcp-load.md) běží samostatně.
Při 100 měřených kontaktech v každé variantě stoupl p95 ze 7,869 na 32,835 ms
bez ztráty kontaktů. Kapacitu virtualbinu je nutné změřit na místě.

## Codex a fyzický pilot

Pro klienta bez externí identity použij [postup se statickým tokenem](mcp-bearer.md) a pokračuj bodem 2.

1. Po [přípravě serveru](mcp-operations.md) vlož do soukromého config.toml
   klienta následující sekci se skutečnou privátní URL. Do prostředí procesu
   dodej přes správce tajemství krátkodobý uživatelský token. Nevkládej ho do
   repozitáře, promptu ani historie příkazů. Po expiraci obnov token a klienta.

   ```toml
   [mcp_servers.ota]
   url = "https://mcp.example.invalid/mcp"
   bearer_token_env_var = "OTA_ACCESS_TOKEN"
   ```

2. Z VPN ověř v read pomocí `ota_devices_list`, `ota_device_get` a
   `ota_device_history` jen povolenou stanici. Zkontroluj nepřítomnost změn
   v katalogu. Pro novou stanici použij v propose [registraci](mcp-proposals.md),
   po schválení přidej její UUID do politiky a odeber právo zakládat další stanice.
   Token zařízení předej mimo MCP. Na již aktivní stanici token neměň.
3. Připrav jednu [SEN66 MQTT](https://github.com/MartinDejmal/sharp-sen66-mqtt-display)
   podle [návodu pro PlatformIO](platformio-client.md). Ověř přesnou desku,
   produkt, dvojici OTA oddílů, velikost slotu, stabilní napájení a možnost
   obnovy přes USB. Zaznamenej původní build, MQTT, displej a běžný interval kontaktů.
4. Povol jen [import vydání](mcp-releases.md) a [vytvoření a zrušení přiřazení](mcp-deployments.md)
   vedle nutných čtecích práv. Požádej Codex o `ota_release_import`, ve webu
   porovnej původ, build, velikost a SHA-256 s důvěryhodným výstupem sestavení.
   Schval, ověř `ota_change_get` a zavolej `ota_deployment_check` pro dané UUID
   a vydání. Při varování o slotu nebo nekompatibilitě nepokračuj.
5. Navrhni `ota_deployment_create`, znovu zkontroluj cíl ve webu a schval.
   Vyčkej na přirozený kontakt, přenos, ověření obrazu a další start.
   V historii ověř confirmed, nový build, funkci senzorů, MQTT, displeje
   a následující kontakt. Při chybě zastav další nabídky a použij připravenou obnovu.
6. Pro druhý vyšší build zajisti předem okno bez kontaktu. Schval přiřazení
   i `ota_deployment_cancel` před dalším check-inem. Ověř absenci nabídky
   a nezměněný build. Vrať oprávnění do read. Zapiš časy, buildy, hash a výsledek
   bez tajemství do #37.

Otevřené zůstávají fyzická instalace a rollback, skutečný IdP včetně přihlášení
a obnovy tokenu, DNS a síťové filtry virtualbinu, důvěryhodný producent a podpis
firmwaru, cílová zátěž a obnova ze skutečného RUBIKu. Testovací issuer vydává
klíče pro ověření předem připravených tokenů. Pilot nepoužívá produkční data.
