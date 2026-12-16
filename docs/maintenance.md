# Retence a audit integrity

Po záloze a migraci databáze spusťte v běžícím kontejneru jeden z příkazů.

```sh
docker compose exec -T ota-server ota-server maintenance run
docker compose exec -T ota-server ota-server maintenance audit
docker compose exec -T ota-server ota-server maintenance run --audit
```

První příkaz provede údržbu, druhý pouze kontrolu binárek, třetí obojí.
Výstup je JSON. Při poškození nebo nedostupnosti obrazu skončí audit s kódem 2.
Pod `integrity` najdete počet prověřených vydání `checked`, seznam `failures`
s ID vydání, stavem a důvodem a seznam `orphan_files` k ruční kontrole.
Osiřelé soubory se automaticky nemažou. Při souběžném uploadu ověřte nález znovu po jeho dokončení.

## Co se změní

- Neaktivní pokusy se stejnou službou jako v API uzavřou jako `unknown`.
- Kontakty se mažou po `CHECKIN_RETENTION_DAYS` dnech (výchozí hodnota 90).
  Původní odpověď lze opakovat do expirace záznamu `request_dedup` po sedmi dnech i při kratší retenci.
- Nepoužité nabídky se mažou 90 dní po vypršení platnosti. Nabídky s pokusem
  zůstávají. Po smazání kontaktu mají jeho nabídky a pozorování prázdné `check_in_id`.
  Pozorování, pokusy, přenosy, události, nasazení a audit správce zůstávají.
- Úklid v `/data/tmp` vybírá pouze běžné soubory `ota-upload-XXXXXXXX.upload`
  starší než 24 hodin s odpovídajícím souborem `.lock`. Aktivní upload drží
  zámek operačního systému přes příjem, validaci i publikaci. Po pádu procesu se
  zámek uvolní. Neznámé názvy a symbolické odkazy zůstávají k ruční kontrole.

Údržba drží obnovovaný zámek v SQLite. Po pádu vyčkejte pět minut od posledního obnovení.
Každá dávka před zápisem ověřuje vlastníka zámku a maže nejvýše 100 záznamů.
Přerušený běh lze zopakovat. Výpočet hashů probíhá mimo zapisovací transakci.

## Oprava binárky

Audit kontroluje cestu, typ, existenci, délku a SHA-256 souboru. Do vydání
zapíše `integrity_status`, `integrity_checked_at` a `integrity_reason`.
Změnu stavu uloží také do auditu správce. Výchozí stav je `unchecked`,
úspěšná kontrola vrací `ok`. Chyby `missing`, `size_mismatch`, `sha256_mismatch`,
`unsafe_path` a `unreadable` blokují nabídky, nové pokusy a přenos příslušného
vydání. Metadata a stav stažení z nabídky se zachovají.

Obnovte přesné původní bajty z důvěryhodné zálohy pod původním názvem
`<sha256>.bin`. Výměnu proveďte při zastavených zápisech. Zopakujte
`maintenance audit` a v detailu vydání ověřte stav i čas kontroly.
Úspěšný audit odstraní blokaci integrity. Stažené vydání zůstává stažené.

## Plánování na hostiteli

Příklad pro cron spouští retenci denně a kontrolu souborů týdně. Upravte adresář a použijte
stejný projekt Compose jako při startu. Prostředí včetně `PUBLIC_BASE_URL` mějte v souboru
`.env` s omezenými oprávněními. Zajistěte doručování chyb z cronu a ochranu výstupu.

```cron
15 3 * * * cd /srv/ota && docker compose exec -T ota-server ota-server maintenance run
45 3 * * 0 cd /srv/ota && docker compose exec -T ota-server ota-server maintenance audit
```

Před offline zálohou pozastavte plánování a vyčkejte na ukončení běžících úloh.
Při použití kontejnerové proxy přidejte k oběma příkazům stejné soubory Compose jako při startu.

## Návrhy MCP

Retence po dávkách nejvýše 100 návrhů uzavře čekající návrhy s dosaženou
expirací jako `expired` (`change_expired`) a uloží audit. Výstup obsahuje
`expired_mcp_changes`. Po 30 dnech od rozhodnutí (u starších koncových záznamů
bez času rozhodnutí od expirace) nastaví `payload_json`, `reason` a `result_json`
na SQL NULL; počet uvádí `redacted_mcp_changes`. Nikdy nemaže deduplikační klíč,
otisky, stav, identitu, časové údaje ani reference auditu. Pole `product` a
`device_id` zůstávají pro ověření oprávnění i po odstranění podrobností.
Načtení takového návrhu vrací uložený stav a ID bez odstraněných podrobností;
neopakuje původní operaci. Sledujte počet čekajících návrhů a růst SQLite DB.
Při startu v režimu read/off se zbývající čekající návrhy uzavřou jako `failed`
s kódem `mcp_disabled` a auditem; bez čekajících návrhů se nic nezapisuje.
