# MCP C · Návrhy změn stanic

[Etapa C](https://github.com/MartinDejmal/ota-update-server/issues/41) přidává
k [čtecím nástrojům](mcp-read.md) dva návrhy a dotaz na stav. O provedení
rozhoduje správce ve webové administraci. MCP nemá nástroj pro schválení,
zamítnutí ani vydání tokenu. Stejný mechanismus používají také
[návrhy změn vydání firmwaru](mcp-releases.md).

## Upgrade a izolovaný pilot

1. I při výchozím `MCP_MODE=off` je nutná migrace z `0005_maintenance`
   na `0006_mcp_changes`. Postupuj podle [návodu k upgradu](recovery.md).
   Zastav službu a údržbu, zálohuj původním image a obnov kopii do samostatného
   volume stejným image. Nad kopií spusť novým image `ota-server db upgrade`
   a ověř obnovu. To platí i pro starší archiv bez tabulky návrhů.
2. Připrav [privátní HTTPS, OAuth a místní politiku](mcp-read.md).
   Nastav `MCP_MODE=propose`. Zkontroluj, že správce přes `PUBLIC_BASE_URL`
   otevře administraci. Odkaz na detail nenahrazuje přihlášení.
3. Pro první test povol klientovi jen založení stanice vybraného produktu.
   Stejné rozsahy musí obsahovat i přístupový token.

```json
{
  "clients": {
    "codex-pilot": {
      "subjects": ["operator"],
      "scopes": ["ota:devices:read", "ota:devices:create"],
      "products": ["sen66"],
      "device_ids": []
    }
  }
}
```

Při založení rozhoduje produkt. Prázdný seznam ID brání čtení existujících
stanic. Po schválení přidej do seznamu konkrétní nové ID, má-li klient
stanici spravovat. Pro odvolání přidej `ota:devices:revoke` do politiky
i tokenu. Ponech `ota:devices:read` pro obě akce.

## Průchod od agenta ke správci

1. Zavolej `ota_device_create` například s těmito argumenty. Použij nové UUID4
   pro každý záměr a skutečné parametry hardware a firmwaru. Důvod musí mít
   po oříznutí 1 až 256 znaků. Je součástí auditu, nevkládej do něj tajemství.

```json
{
  "request_id": "6072e882-7303-4aeb-a25f-8f97062c94af",
  "reason": "Registrace laboratorní stanice SEN66",
  "name": "lab",
  "product": "sen66",
  "chip": "esp32c3",
  "hardware_revision": "r1",
  "ota_layout": "ab",
  "signing_profile": "prod"
}
```

2. Předej správci `review_url` a čas `expires_at`. Při výpadku zopakuj
   nezměněný požadavek se stejným `request_id`. Vrátí se tentýž návrh.
   Změna akce, parametrů nebo důvodu vede k `idempotency_conflict`.
3. Správce otevře **Návrhy změn** na `/admin/changes`, zkontroluje autora,
   cíl, dopad a čas a návrh samostatně schválí nebo odůvodněně zamítne.
   GET nic neprovádí. Web používá POST na
   `/api/v1/admin/changes/{id}/approve` nebo `/api/v1/admin/changes/{id}/reject`
   s relací a CSRF. Opakované schválení nemá další účinek.
4. Zavolej `ota_change_get` s jediným argumentem `change_id` z návrhu.
   Stav smí číst stejný vydavatel, subjekt a klient s potřebnými právy.
   Jen `applied` potvrzuje provedení. `result.id` označuje stanici
   a `result.credentials_active` zachycuje stav v okamžiku provedení.
5. Nová stanice zatím nemá token. Správce na jejím detailu provede rotaci,
   předá token obsluze bezpečně mimo MCP a ověří check-in.
6. Pro test odvolání použij `ota_device_revoke_token` s `device_id`,
   novým `request_id` a `reason`. Po schválení očekávej u check-inu se starým
   tokenem HTTP 401. Historie a přiřazení zůstávají zachované.

## Platnost a údržba

Na klienta připadá nejvýše 50 platných návrhů ve stavu `pending`. Návrh
vyprší za deset minut nebo při expiraci původního tokenu, podle toho,
co nastane dřív. Nový token tuto lhůtu neprodlouží. V režimu `propose`
server čte politiku při autentizaci i před rozhodnutím. Ověř, že aktualizovaný
soubor vidí i kontejner. Server neukládá JWT a nedotazuje se IdP na předčasné
odvolání jednotlivého tokenu. Pro okamžité odebrání přístupu uprav místní politiku.

Změna oprávnění nebo rotace tokenu před schválením může ukončit návrh jako
`stale` s HTTP 409. Po `stale`, `expired`, `failed` nebo `rejected`
zkontroluj aktuální stav a případně vytvoř nový návrh s novým UUID.
Při startu v režimu `read` nebo `off` se čekající návrhy trvale uzavřou
jako `failed` s kódem `mcp_disabled`. Při [obnově](recovery.md) se uzavřou
spolu se zrušením relací. Opětovné zapnutí je neoživí.
[Údržba](maintenance.md) po 30 dnech odstraní podrobnosti ukončeného návrhu,
zachová stav, deduplikaci a audit. Pole `impact` a `result` pak mohou být null.
