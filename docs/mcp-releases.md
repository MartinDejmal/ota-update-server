# MCP D · Vydání firmwaru

[Etapa D](https://github.com/MartinDejmal/ota-update-server/issues/42) rozšiřuje
[schvalování ve webové administraci](mcp-proposals.md). Každá operace vyžaduje
samostatný návrh, nový `request_id` typu UUID4 a důvod o délce 1 až 256 znaků.
Při výpadku zopakuj stejný vstup se stejným ID. Sleduj stav přes
`ota_change_get` s `change_id`. Teprve `applied` potvrzuje úspěch.

## Nastavení pro pilot

Použij databázi z etapy C (`0006_mcp_changes`), jeden proces aplikace a
[privátní HTTPS a OAuth](mcp-read.md). Výchozí režim zůstává `off`.
Do soukromého override pro Compose přidej k již nastaveným hodnotám MCP
následující položky. Uprav zdrojovou cestu podle hostitele.

```yaml
services:
  ota-server:
    environment:
      MCP_MODE: propose
      MCP_INBOX_DIR: /inbox
    volumes:
      - type: bind
        source: /srv/ota/inbox
        target: /inbox
        read_only: true
        bind:
          create_host_path: false
```

Na hostiteli předem vytvoř samostatný lokální adresář mimo datový svazek.
Zápis povol pouze důvěryhodnému producentovi. UID 10001 v kontejneru musí
mít právo číst soubory a procházet adresář. Ověř výslednou konfiguraci
přes `docker compose config` a znovu vytvoř kontejner. Server na Linuxu
kontroluje samostatný mount v `/proc/self/mountinfo`, příznak jen pro čtení
a oddělení od `DATA_DIR`. Samotný read-only kořen kontejneru nestačí.
Bez dostupného důvěryhodného inboxu zmizí import z `tools/list` a přímé
volání selže. Ruční upload, poznámky a vyřazení inbox nevyžadují.

Příklad politiky pro klienta s právem navrhnout import a opravit poznámky
jediného produktu. Stejná oprávnění musí obsahovat přístupový token.

```json
{
  "clients": {
    "codex-pilot": {
      "subjects": ["operator"],
      "scopes": ["ota:releases:read", "ota:releases:import", "ota:releases:edit"],
      "products": ["sen66"],
      "device_ids": []
    }
  }
}
```

## Předání z CI a založení vydání

1. Producent vygeneruje nové UUID4 pro artefakt. Zapíše dokončený obraz
   aplikace do dočasného souboru ve stejném adresáři, ověří velikost a SHA-256,
   synchronizuje data na disk a soubor uzavře. Atomicky jej přejmenuje na
   `<uuid>.bin` s malými písmeny. ID nikdy nerecykluje a zveřejněný soubor
   už nemění. Nepoužívej odkazy, zařízení ani pojmenované roury.
2. Z důvěryhodného výstupu buildu předej agentovi jen ID, počet bajtů,
   SHA-256 a metadata. Agent nepotřebuje SSH ani přístup do Dockeru.
   Pro `ota_release_import` nahraď všechny ilustrační hodnoty skutečnými.

```json
{
  "request_id": "282ab6e1-b4c8-45fe-9d6a-6392da04e115",
  "reason": "Registrace laboratorního buildu 42",
  "artifact_id": "14477363-e0bf-4bed-940b-fbfb6a848e98",
  "expected_size": 786432,
  "expected_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "metadata": {
    "product": "sen66",
    "hardware_revision": "v1",
    "chip": "esp32",
    "ota_layout": "ab",
    "signing_profile": "test",
    "build": 42,
    "version": "1.2.0",
    "notes": "Laboratorní ověření měření"
  }
}
```

3. Správce otevře `review_url` a porovná zdroj, ID, všech pět polí
   kompatibility, build, verzi, velikost a hash s nezávislým záznamem CI.
   Zkontroluje také poznámky. Při nesouladu návrh zamítne.
4. Až při schválení server čte obraz po blocích do vlastního dočasného souboru.
   Ověří skutečnou délku a SHA-256 a použije stejnou validaci ESP a publikaci
   jako ruční upload. Oba vstupy sdílejí `MAX_FIRMWARE_BYTES` a
   `MAX_CONCURRENT_UPLOADS`. Ověření pravosti podpisu zůstává na zařízení.
   Po přenosu server znovu prověří relaci, CSRF, platnost návrhu, oprávnění
   a unikátnost dvojice produkt a build.
5. Ověř přes `ota_release_get` ID z `result.id`, build, velikost a SHA.
   **Import nevytváří přiřazení.** Producent může po uzavření všech návrhů
   k artefaktu odstranit vstup. OTA server používá vlastní kopii v datovém svazku.

## Změny existujícího vydání

Oba nástroje vyžadují `ota:releases:read` a společná pole `request_id` a
`reason`. ID vydání je `release_id`, odlišné od původního `artifact_id`.

| Nástroj | Další oprávnění | Vstup a dopad |
|---|---|---|
| `ota_release_set_notes` | `ota:releases:edit` | `release_id` a celý nový text `notes` do 4096 znaků. Prázdný text poznámky odstraní. Změna původního textu během čekání zneplatní návrh. |
| `ota_release_withdraw` | `ota:releases:withdraw` | `release_id`. Vyžaduje plný rozsah, tedy `products` i `device_ids` nastavené na `"*"`. Zablokuje další distribuci a zachová binárku i historii. |

Vyřazení svěř jen výslovně pověřené identitě. Návrh ukáže počet aktivních
přiřazení a prvních 50 ID. Správce na webu zkontroluje úplný seznam.
Změna množiny vyžaduje nový návrh. Již stažený obraz může stanice dokončit,
server nevrací starý firmware.

## Chyby a kontrola

- Při HTTP 429 nebo 503 načti stav. Pokud je stále `pending`, ověř kapacitu,
  připojení inboxu, dostupnost vstupu a místo na disku. Správce může schválení
  zopakovat do expirace. Při odhlášení je třeba nová platná relace.
- Odlišná data, vadný obraz nebo mezitím registrovaný build nesmějí vytvořit
  vydání. Po `failed` nebo `stale` prověř příčinu i katalog a případnou
  opravu předlož jako nový návrh. Při selhání transakce může zůstat publikovaný
  soubor bez záznamu. Prověř [audit úložiště](maintenance.md), sdílené obrazy nemaž ručně.
- `bash tests/smoke-compose.sh` vytvoří izolovaný svazek, ověří předání
  producentem a příjem pod UID 10001 v režimu jen pro čtení. Test používá
  syntetický obraz. Před nasazením zvlášť ověř reálný výstup CI, oprávnění
  hostitele, produkční IdP a ověření podpisu na cílovém ESP32.
