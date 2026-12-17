# Soukromé MCP na virtualbinu pro Soptíka

Výchozí stav je `off`. Zapnutí vyžaduje nový image, politiku a dvě oddělené HTTPS adresy.
[Základní provoz](virtualbin-rubik.md) popisuje původní verzi. Pro MCP připni schválenou
revizi obsahující etapu F a zaznamenej commit, ID obou images a verzi schématu.
SQLite, WAL a firmware patří na lokální volume `ota-prod_ota-data`. Na RUBIK přes
NFS ukládej jen hotové offline zálohy. Zachovej stávající projekt a ověř skutečný
mount v běžícím kontejneru před změnou.

## Volba autentizace

Výchozí `MCP_AUTH_MODE=oauth` používá IdP a JWKS. Pro provoz bez IdP postupuj
podle [statických Bearer tokenů](mcp-bearer.md). V tom případě vynech konfiguraci
IdP a jeho síťových závislostí, v preflightu se klíče nestahují a discovery
vrací 404 i z VPN. Při incidentu odstraň otisk z politiky. Síťová izolace,
zálohy, schvalování, kontrola OTA i postup vypnutí platí pro oba režimy.

## Síť a identita

1. Na virtualbinu ponech stávající proxy před `127.0.0.1:8000`. Na veřejném OTA
   hostu odmítej MCP i discovery včetně kódovaných a normalizovaných variant.
   Správu `/admin` a `/api/v1/admin` včetně podcest omez samostatně na správce.
   Veřejné klientské API ESP32 a adresy stahování neměň.
2. Zřiď privátní DNS, důvěryhodný certifikát a firewall pro správní síť/VPN.
   Kontroluj skutečného klienta na první proxy, vynucuj shodu SNI a Host.
   Na privátním hostu pošli upstreamu výhradně přesné cesty `/mcp` a
   `/.well-known/oauth-protected-resource/mcp`. Ostatní včetně admin a OTA vrať 404.
   Zachovej Host, Origin, Authorization a MCP hlavičky, nastav ověřené schéma HTTPS,
   přepiš podvržené forwarding hlavičky. Důvěřuj jen adrese proxy viděné aplikací.
   Vypni kompresi, logování query, těl, hlaviček i diagnostické výpisy proxy.
3. Nastav u IdP klienta, uživatele a krátkodobý přístupový token pro přesné publikum
   rovné MCP_RESOURCE_URL. Zkontroluj čas, DNS a odchozí HTTPS k JWKS z kontejneru.
   Použij [formát tokenu a vzor politiky](mcp-read.md). Ulož `policy.json` do
   vyhrazeného adresáře čitelného UID 10001, zapisovat smí jen správce.
   Omez klienta na konkrétní subjekt, produkt a UUID stanice. Začni s právy ke čtení.
   Nativní klient bez Origin nepotřebuje povolené webové originy.

Do `/etc/ota/production.env` s právy 0600 doplň po nahrazení příkladů následující hodnoty.
Ponech PUBLIC_BASE_URL, TRUSTED_PROXY_IPS a OTA_PORT základní instalace.

```dotenv
MCP_MODE=off
MCP_RESOURCE_URL=https://mcp.example.invalid/mcp
MCP_ISSUER=https://idp.example.invalid/tenant
MCP_JWKS_URL=https://idp.example.invalid/tenant/keys
MCP_ALLOWED_ORIGINS=
MCP_CONFIG_DIR=/etc/ota/mcp
MCP_INBOX_DIR=/srv/ota/inbox
```

## Upgrade a aktivace

V čistém checkoutu připrav image. Pro import připoj za poslední soubor Compose
ještě `-f compose.mcp-inbox.yaml`. Předem vytvoř lokální adresář pouze pro
[dokončené artefakty](mcp-releases.md). Zapisuje do něj jen důvěryhodný producent.

```bash
cd /opt/ota-server
dc() { docker compose -p ota-prod --env-file /etc/ota/production.env \
  -f compose.yaml -f compose.mcp-host.yaml "$@"; }
dc config --quiet
dc build ota-server
MCP_MODE=read dc run --rm --no-deps ota-server mcp-preflight
```

Při chybě zastav postup. Preflight čte nastavení, kontroluje rozdílné hosty,
politiku, případný read-only inbox a načte ověřovací klíče přes TLS bez změny DB.
Přihlášení, oprávnění konkrétního tokenu a pravidla na proxy ověř samostatně.

1. Pozastav údržbu a zápisy, zastav aplikaci. Pomocí původního image proveď
   [zálohu a zkušební obnovu](recovery.md) do nového lokálního volume.
   Na kopii novým image spusť `db upgrade` z `0005_maintenance` na
   `0006_mcp_changes` a `recovery-verify`. Při neshodě nepokračuj.
2. Na odstaveném originálu spusť `dc run --rm --no-deps ota-server db upgrade`
   i při vypnutém MCP. Spusť `dc up -d --wait ota-server`. Ověř
   `/health/ready`, kontakt stanice a 404 na obou MCP cestách.
3. Změň trvale MCP_MODE na `read` v souboru prostředí, zruš dočasné přepsání
   v shellu. Spusť `dc up -d --force-recreate --wait ota-server`.
   Zvenčí nesmí být dostupná žádná MCP cesta ani při změně Host, Origin či
   X-Forwarded-For. Z VPN ověř discovery 200, správnou resource, výzvu 401
   při POST bez tokenu, zákaz admin a device API a [čtení Codexem](mcp-acceptance.md).
4. Teprve po kontrole rozšiř politiku a token o nutná práva, zopakuj preflight
   pro `propose`, ulož režim a znovu vytvoř kontejner. Ověř
   `dc exec -T ota-server ota-server mcp-preflight`. Po každé změně politiky
   opakuj vytvoření kontejneru a zkoušku oprávnění. Obnov údržbu.

### Alternativa se samostatným Caddy

Na stroji s volnými porty 80/443 použij v pořadí `compose.yaml`,
`compose.caddy.yaml`, `compose.mcp.yaml` a volitelně inbox. Doplň OTA_DOMAIN
a MCP_DOMAIN bez schématu, MCP_MANAGEMENT_CIDRS jako mezerami oddělené sítě
skutečných klientů. Zajisti možnost vydání a obnovy certifikátu pro oba hosty.
[Veřejný vzor](../deploy/Caddyfile) blokuje MCP, přístup ke správě omez ještě
na vstupu. [Privátní vzor](../deploy/Caddyfile.mcp) ověřuje adresu přímého
protějšku. Nepovol celý rozsah jiné proxy nebo NAT. Zkontroluj odchozí síť
mcp-egress. Kvůli pevné IP nespouštěj další instanci přes run vedle běžící
služby. Předem použij host overlay pro preflight, po startu ověř přes exec.
Při změně rout obnov také kontejner Caddy.

## Dohled a nouzové vypnutí

Sleduj připravenost, četnost a p95 kontaktů, poslední verze a potvrzení,
volné místo, RSS, čekání SQLite, 5xx a stáří záloh. Pro MCP sleduj 401/403,
konflikty 409, expirace návrhů a 429. Respektuj Retry-After, omez souběh
a porovnej s [měřením](mcp-load.md). Při výpadku IdP mohou platit klíče v cache,
po studeném startu musí ověření selhat uzavřeně. Ověř další check-in a přenos.
Při zhoršení OTA nebo podezření na zneužití postupuj následovně.

1. Uzavři privátní host i schvalování změn v administraci včetně
   `/api/v1/admin/changes`. Zastav klienta, u IdP odvolej přístup.
2. Nastav trvale `MCP_MODE=off`, spusť `dc up -d --force-recreate --wait ota-server`.
   Pokud chybí mount nebo konfigurace, použij stejný projekt, image a data jen
   s `compose.yaml` za host proxy. Ověř 404 na obou MCP cestách, ready a check-in.
3. V auditu ověř ukončení čekajících návrhů a zachování schválených přiřazení.
   Rizikové přiřazení zruš samostatně ve správě před kontaktem stanice.
   Vypnutí MCP nevrací již instalovaný firmware.
4. Při návratu image použij pouze kompatibilní schéma. Pro starší schéma obnov
   odpovídající archiv původním image do dalšího lokálního volume, ověř ho
   a přepni mount po odsouhlasení ztráty novějších zápisů. Uchovej původní data.
   Po obnově ověř zneplatnění čekajících návrhů, zkontroluj přiřazení a tokeny
   proti auditu a nevydávej automaticky staré požadavky. Začni opět s vypnutým MCP.
