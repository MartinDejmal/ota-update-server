# Protokol ověření etapy 6

Dne 14. 12. 2026 proběhla izolovaná zkouška pomocí `bash tests/smoke-operations.sh`
na Docker Desktop s Linux kontejnery. Skript vytvoří vlastní projekt bez veřejných portů,
s lokální certifikační autoritou Caddy, a po doběhnutí odstraní jeho testovací volumes.

| Položka | Naměřená hodnota |
| --- | --- |
| Docker Engine / Compose | 29.8.2 / 5.6.0 |
| Caddy / Python / SQLite | 2.11.9 / 3.12.12 / 3.46.1 |
| Revize Alembic | `0005_maintenance` |
| Projekt a volumes | `ota-ops-local-447-25767` s příponami `_ota-data`, `_backup`, `_recovered` |
| Lokální image použitý pro zálohu i obnovu | `sha256:07a37761c44a9691994664f3015b4c519999399bd3d5617476509c41176ddd87` |
| Vznik zálohy / konec obnovy (UTC) | 22:16:08.175 / 22:16:09.779 |
| Celý příkaz obnovy včetně spuštění kontejneru | 1,596 s |
| Kopie a kontrola cíle po validaci vstupu | 0,071 s |
| SHA-256 syntetického souboru (8 388 608 B) | `5d0f54671494c5e108c6a56fc3f1eacd2541dbb4f0b5de1ebb1d05d4cdb4d84f` |

1. Klient ověřil certifikát a jméno `caddy.localhost`. Při limitu jednoho přenosu
   vrátil další GET 429 s `Retry-After`. Check-in během přenosu obdržel rozhodnutí
   `attempt_active`. Po odpojení prošel opakovaný GET s HTTP 200, správnou délkou
   a hashem bez komprese. Šestý check-in narazil na testovací limit pěti kontaktů.
2. Chybné tělo vrátilo 400. Kontrolní řetězec z hlaviček, query a těla se nevyskytl
   ve společném výstupu logů proxy a serveru. Záznamy obsahovaly `trace_id`.
3. Po zastavení zápisů prošla údržba s auditem. Zdroj byl během zálohy připojen
   pouze ke čtení. Obnova do nového volume bez sítě ověřila SQLite i cizí klíče.
   Zůstala jedna stanice, jedno potvrzení a dva záznamy přenosů. Jedna původní
   relace správce byla zneplatněna. Obnovené bajty odpovídaly originálu, všechny hashe
   zdrojového volume zůstaly stejné.
4. [Testy obnovy](../tests/test_recovery.py) navíc ověřují chybnou kopii,
   historii potvrzení i selhání, přihlášení a autorizovaný přenos po obnově.

Časy platí pro tento vzorek a lokální disk. Veřejná DNS a ACME, škálování, ARM64
a fyzické zařízení ESP32 nebyly předmětem zkoušky.
