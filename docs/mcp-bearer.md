# MCP se statickým Bearer tokenem bez IdP

Volitelný režim pro důvěryhodné klienty v privátní síti. Každý klient má vlastní
náhodný token a jednoho uživatele. Kdo získá token, může až do jeho odvolání nebo
expirace používat všechna oprávnění daného klienta. Používej výhradně privátní
HTTPS podle [provozního návodu](mcp-operations.md). Zachovej omezení VPN,
kontrolu Host a Origin i zákaz logování Authorization. Nepoužívej token stanice.

## 1. Vygeneruj token na klientovi

V Bash na důvěryhodné stanici bez trasování příkazů spusť následující příkazy.
Vypíše se pouze otisk. Ulož samotnou hodnotu OTA_ACCESS_TOKEN bezpečně do
správce tajemství, pokud ji budeš potřebovat i po ukončení shellu.

```bash
set +x
export OTA_ACCESS_TOKEN="$(python3 -c 'import secrets; print("mcp_" + secrets.token_hex(32))')"
python3 -c 'import hashlib, os; print(hashlib.sha256(os.environ["OTA_ACCESS_TOKEN"].encode("ascii")).hexdigest())'
```

Token má prefix `mcp_` a 64 malých hexadecimálních znaků. SHA-256 počítej z celé
hodnoty včetně prefixu, bez nového řádku a bez slova Bearer. Na server přenes jen
otisk. Pro každý server a klienta vygeneruj nový token.

## 2. Nastav server

Pro oba Compose overlaye (`compose.mcp-host.yaml` i `compose.mcp.yaml`) nastav
v prostředí následující hodnoty. Nahraď adresu privátním jménem a odstraň
MCP_ISSUER a MCP_JWKS_URL i z prostředí shellu. Při zapnutém MCP server
odmítne smíšenou konfiguraci. Bez explicitní volby zůstává výchozí OAuth.

```dotenv
MCP_MODE=read
MCP_AUTH_MODE=bearer
MCP_RESOURCE_URL=https://mcp.example.invalid/mcp
MCP_CONFIG_DIR=/etc/ota/mcp
MCP_ALLOWED_ORIGINS=
```

Do `/etc/ota/mcp/policy.json` vlož politiku čitelnou UID 10001 a zapisovatelnou
jen správcem. Nahraď otisk, produkt, UUID, identitu a datum expirace vlastními
hodnotami. Každý záznam musí mít právě jeden subjekt a unikátní otisk.
Volitelná položka `bearer_expires_at` vyžaduje časové pásmo. Bez ní je token
platný až do odvolání. Doporučená je časově omezená platnost.

```json
{
  "clients": {
    "codex-pilot": {
      "subjects": ["operator"],
      "bearer_sha256": "<64 malých hexadecimálních znaků otisku>",
      "bearer_expires_at": "2027-01-31T12:00:00Z",
      "scopes": ["ota:devices:read", "ota:history:read"],
      "products": ["sharp-sen66"],
      "device_ids": ["20d82368-beb9-4738-8016-f661bd30b312"]
    }
  }
}
```

Oprávnění vycházejí z politiky a režimu serveru. Pro návrhy použij až po ověření
čtení `MCP_MODE=propose` a doplň [potřebné rozsahy](mcp-proposals.md).
Návrhy dál vyžadují schválení ve webu a platí nejvýše deset minut nebo do
expirace tokenu, podle toho, co přijde dřív. Databázové schéma se vůči etapě F nemění.

Podle [postupu pro virtualbin](mcp-operations.md) ověř konfiguraci pomocí
`mcp-preflight`, znovu vytvoř kontejner a zkontroluj připravenost a kontakt ESP32.
Preflight ověřuje politiku bez spojení s IdP. Shodu otisku s tokenem ověří až klient.

## 3. Připoj Codex a ověř přístup

V soukromém config.toml klienta nastav vlastní URL a spusť Codex s proměnnou
OTA_ACCESS_TOKEN. Hodnota obsahuje pouze token. Klient přidává hlavičku
`Authorization: Bearer <token>`. Token neposílej v URL, promptu ani těle požadavku.

```toml
[mcp_servers.ota]
url = "https://mcp.example.invalid/mcp"
bearer_token_env_var = "OTA_ACCESS_TOKEN"
```

Z VPN ověř `ota_devices_list` a historii vybrané stanice. Chybějící, nesprávný
či prošlý token vrátí 401 s výzvou `Bearer realm="mcp"`. OAuth discovery v tomto
režimu vrací 404. Server nepřijme JWT ani se při chybě nepřepne na OAuth.

## 4. Rotace a odvolání

Vygeneruj nový token a atomicky nahraď soubor politiky s novým otiskem ve
stejném připojeném adresáři. Pro odvolání odstraň celý záznam klienta.
Každý nový požadavek i schválení návrhu znovu čte politiku. Po výměně otisku
původní token přestane fungovat a jeho čekající návrhy už nelze schválit.
Ověř 401 se starým tokenem a povolené nástroje s novým. Dříve schválená
nasazení zkontroluj samostatně. Při změně režimu autentizace znovu vytvoř
kontejner a zopakuj preflight.
