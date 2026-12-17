# MCP B · Čtení dat OTA serveru

Od [etapy E](mcp-deployments.md) server poskytuje devět
čtecích nástrojů přes Streamable HTTP. Server ve výchozím stavu běží s
`MCP_MODE=off`. Vypnutý modul nezveřejňuje MCP ani jeho metadata. V režimu
`read` agent smí číst povolené záznamy. V režimu `propose` může také
[navrhnout založení stanice nebo odvolání tokenu](mcp-proposals.md),
[změny vydání firmwaru](mcp-releases.md) a [nasazení](mcp-deployments.md).

## Ověření bez přístupu k infrastruktuře

V čistém checkoutu s Pythonem 3.12 spusť v Bash následující příkazy.

```bash
uv sync --locked
uv run --locked pytest -q tests/test_mcp_*.py
# Volitelná kontrola s nainstalovaným Codex CLI v PATH
OTA_TEST_CODEX=1 uv run --locked pytest -q tests/test_mcp_gateway.py::test_tls_client
```

V PowerShellu zapni volitelný test pomocí `$env:OTA_TEST_CODEX="1"`.
[Test přes TLS](../tests/test_mcp_gateway.py) spustí Uvicorn na dvou náhodných
portech loopbacku. Jeden proces aplikace obslouží stanici a MCP, druhý server
poskytne zkušební JWKS. Test vytvoří dočasnou CA, podepíše krátkodobý přístupový
token a založí databázi s jednou stanicí, vydáním a přiřazením. Ověří
metadata, výzvu 401, seznam nástrojů, všech devět volání SDK a shodu textu s
`structuredContent`. Volitelně spustí `codex app-server` s dočasným CODEX_HOME
a předá mu token prostředím. Ověří nabídku nástrojů a ID stanice vrácené
voláním `ota_devices_list`. V další instanci ověří [návrhy a schválení až po potvrzení instalace](mcp-acceptance.md). Neodesílá prompt modelu.

Lokálně ověřeno 16. 12. 2026 s Pythonem 3.12.12, mcp 2.3.0, PyJWT 2.15.1
a Codex CLI 0.177.3. [Test transportu](../tests/test_mcp_transport.py)
kontroluje revize 2025-06-18 a 2026-07-28. Pilot používá připravený přístupový
token. Přihlášení člověka u skutečného poskytovatele, obnova tokenů,
privátní DNS, důvěra proxy a dostupnost z virtualbin zůstávají k ověření
při nasazení. Viz [průzkum klienta v etapě A](mcp-stage-a.md).

## Nastavení pro izolovaný pilot

Pro [statický Bearer token](mcp-bearer.md) použij samostatný postup. Následující příklad popisuje výchozí OAuth.

OTA server ověřuje přístupové tokeny vydané externím autorizačním serverem.
Použij privátní HTTPS jméno pro MCP, oddělené od veřejného OTA hostu.
Příklad prostředí aplikačního procesu předpokládá funkční [OTA instalaci](operations.md).

```dotenv
MCP_MODE=read
MCP_RESOURCE_URL=https://mcp.example.invalid/mcp
MCP_ISSUER=https://idp.example.invalid/tenant
MCP_JWKS_URL=https://idp.example.invalid/tenant/keys
MCP_ALLOWED_ORIGINS=https://console.example.invalid
MCP_POLICY_FILE=/run/ota/policy.json
```

Do procesu předej všechny hodnoty přímo. Základní compose.yaml je do kontejneru
automaticky nepřenáší. Pro pilot použij [Compose overlay a preflight](mcp-operations.md).
Při změně politiky službu znovu spusť. Neplatný soubor při zapnutém modulu
zabrání startu. Vypnutí vyžaduje nastavit off a znovu vytvořit kontejner.

Na veřejné proxy zablokuj MCP včetně variant cest. Na privátní proxy povol
pouze přesné cesty `/mcp` a `/.well-known/oauth-protected-resource/mcp`.
Zachovej Host včetně případného explicitního portu, původní Origin, hlavičky
MCP a Authorization. Vypni záznam těl, query a citlivých hlaviček. Zajisti
ověřené HTTPS do IdP pro načítání klíčů. Síť Dockeru musí umožnit DNS a odchozí
spojení k JWKS. Privátní host Caddy vyžaduje `compose.mcp.yaml` nad `compose.caddy.yaml`.
Nativní klient smí vynechat Origin. Příchozí Origin musí přesně odpovídat
některé z čárkou oddělených HTTPS adres bez cesty. Prázdný seznam nepovolí
žádný přítomný Origin. Aplikace nepovoluje obecný přístup přes CORS.

### Politika

Příklad souboru `/run/ota/policy.json` pro jednoho klienta a jednu stanici.

```json
{
  "clients": {
    "codex-pilot": {
      "subjects": ["operator"],
      "scopes": ["ota:devices:read", "ota:history:read", "ota:releases:read", "ota:deployments:read"],
      "products": ["sharp-sen66"],
      "device_ids": ["20d82368-beb9-4738-8016-f661bd30b312"]
    }
  }
}
```

Klíč klienta musí odpovídat `client_id` a člen seznamu subjects hodnotě `sub`.
Oprávnění platí jen při současném povolení tokenem a politikou. Omezení podle
produktu platí i na katalog vydání. Omezení ID stanoví viditelné stanice,
jejich historii a nasazení. Seznam `[]` nepovolí nic v dané množině.
Pouze řetězec `"*"` místo seznamu označuje neomezený rozsah. Zvaž, komu
povolíš globální počty. Příklad výše je neposkytne.

### Přihlášení klienta

Nastav klientovi URL z MCP_RESOURCE_URL. Při chybějícím tokenu server vrací
401 s Bearer challenge a odkazem na veřejná metadata chráněného zdroje.
Metadata poskytují issuer, URL zdroje a podporovaná oprávnění podle
[autorizace MCP](https://modelcontextprotocol.io/specification/latest/basic/authorization).
Zaregistruj klienta u poskytovatele a zapiš skutečné client_id do politiky.
Pro test s již vydaným tokenem lze v dočasné [konfiguraci Codex](https://developers.openai.com/codex/mcp/)
použít tuto sekci. Hodnotu OTA_ACCESS_TOKEN předej bezpečně prostředím.

```toml
[mcp_servers.ota]
url = "https://mcp.example.invalid/mcp"
bearer_token_env_var = "OTA_ACCESS_TOKEN"
```

Server podporuje JWT access token s hlavičkou `typ=at+jwt`, RS256 a kid.
Vyžaduje iss, aud zahrnující přesnou URL zdroje, exp, iat, sub a client_id.
Ověřuje také nbf, pokud je uvedeno. Scope je řetězec oddělený mezerami.
Cookie, token stanice ani ID token nenahrazují přístupový token.
Klíče JWKS se uchovávají nejvýše 300 sekund, další pokus o načtení proběhne
nejdříve za 30 sekund. Při výpadku IdP stále fungují ověřitelné tokeny
se známým platným klíčem v cache. Bez platného klíče MCP odmítne přístup.
Server neprovádí online introspekci. Používej krátké platnosti a počítej
s prodlevou při rotaci klíčů. Při nutnosti okamžité blokace odeber oprávnění
v politice a restartuj službu nebo uzavři přístup na privátní proxy.

## Nástroje a limity

| Nástroje | Potřebná oprávnění | Význam |
|---|---|---|
| `ota_devices_list`, `ota_device_get` | ota:devices:read | Kontakt, pozorovaný firmware a v detailu poslední potvrzená instalace |
| `ota_device_history` | ota:devices:read a ota:history:read | Časová osa bez syrové diagnostiky, filtr času, typu, vydání nebo nasazení |
| `ota_releases_list`, `ota_release_get` | ota:releases:read | Katalog a dostupnost, v detailu SHA-256, poznámky a výsledek posledního auditu |
| `ota_deployments_list`, `ota_deployment_get` | ota:deployments:read | Stav řízení a výsledek, v detailu retry a timeout_due bez exspirace pokusu |
| `ota_deployment_check` | ota:devices:read, ota:releases:read a ota:deployments:read | [Kontrola přiřazení](mcp-deployments.md) bez rezervace nebo zápisu |
| `ota_overview` | ota:overview a oba rozsahy `"*"` | Celkové provozní počty |

Příklad pro `ota_device_history` používá skutečné ID z `ota_devices_list`.
Nahraď ukázkové ID a začni bez kurzoru.

```json
{"device_id":"20d82368-beb9-4738-8016-f661bd30b312","kind":"check_in","limit":10}
```

Čti přesná schémata z tools/list. Časy uváděj s časovým pásmem. Seznamy
mají limit 1–50, výchozí 20. Pokračuj s `next_cursor` v poli `cursor`
a stejnými filtry, dokud není null. Kurzor je vázaný na identitu, oprávnění
a nástroj. Po restartu nebo při invalid_cursor začni od první stránky.
Stránka se může zkrátit podle velikosti. Detail vydání značí zkrácení
poznámek pomocí notes_truncated. Jména a poznámky jsou nedůvěryhodná data.

Limit vstupu je 64 KiB včetně postupného přenosu, výstupu 128 KiB včetně
obálky. Aplikace povolí dvě souběžná volání, 30 POST za minutu na subjekt
a vlastní IP rozpočet podle REQUEST_RATE_LIMIT a REQUEST_RATE_WINDOW_SECONDS.
Check-in a health mají oddělenou kapacitu. Při 429 použij Retry-After.
403 může znamenat odmítnutý Host, Origin nebo nedostatečná oprávnění.
Skrytý objekt a neexistující ID mají stejný výsledek not_found. Chyby
nástroje vracejí isError, bezpečný kód a trace_id pro dohledání v logu.
Stažení binárky samo nepotvrzuje instalaci.
