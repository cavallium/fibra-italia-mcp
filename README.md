# fibra-italia-mcp

Server [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) per verificare la copertura reale in fibra ottica (**FTTH / FTTC / FWA**) in Italia, combinando banche dati istituzionali ufficiali (**AGCOM**, **ISTAT**, **Connetti Italia PNRR**, **Infratel BUL**) e una verifica commerciale live senza CAPTCHA (**Aruba Connectivity**, opzionale e disattivabile).

An MCP server for Italian fiber-optic coverage combining verified institutional datasets and optional live commercial FTTH sellability checks through a deterministic consensus engine.

---

## Funzionalità principali / Capabilities

Il server espone **2 tool MCP**:

1. **`check_address_fiber`** — Verifica a livello di **singolo civico** (`comune`, `indirizzo`, `civico` opzionale, `provincia` opzionale):
   - Vendibilità commerciale reale **FTTH** (`real_sellable_ftth`), velocità massima in download/upload (`1G / 2.5G / 10G XGS-PON` o velocità stimata FTTC/FWA), operatori wholesale FTTH attivi (es. **FiberCop**, **Open Fiber**, **Fastweb**), codice **EGON**, cella **AGCOM 20m×20m**, coordinate WGS84 e stato civico **PNRR Italia a 1 Giga**.
   - Sintesi tramite tabella decisionale deterministica a 16 regole (zero falsi positivi silenziosi: i comuni omonimi restituiscono candidati di disambiguazione espliciti; numeri civici mancanti o esponenti/colori diversi non vengono mai sostituiti).
2. **`get_municipality_coverage`** — Statistiche ufficiali a livello di **comune** (nome, codice ISTAT a 6 cifre, codice ISTAT storico pre-2026 Sardegna es. `090047`, o codice catastale):
   - Percentuali ufficiali **AGCOM** di copertura FTTH (`DESI%` e `griglia 20m%`), famiglie/indirizzi/celle coperte e data di aggiornamento.
   - Avanzamento **PNRR Italia a 1 Giga** (Connetti Italia) con lotto e operatore assegnatario.
   - Avanzamento lavori aree bianche **Infratel BUL** (fibra, FWA wireless, stato PCN).

---

## Installazione e configurazione client MCP / Installation & Configuration

Richiede **Python >= 3.10** e [`uv`](https://docs.astral.sh/uv/) (o `uvx`).

### Avvio rapido con `uvx` (senza clonare il repository)

```bash
uvx --from git+https://github.com/cavallium/fibra-italia-mcp fibra-italia-mcp
```

### Avvio locale da sorgente

```bash
git clone https://github.com/cavallium/fibra-italia-mcp.git
cd fibra-italia-mcp
uv sync
uv run fibra-italia-mcp
```

### Configurazione Claude Desktop / Cursor / Antigravity

Aggiungi il server alla configurazione JSON del tuo client MCP (es. `claude_desktop_config.json`, `.cursor/mcp.json`, o configurazione MCP di Antigravity):

```json
{
  "mcpServers": {
    "fibra-italia": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/cavallium/fibra-italia-mcp",
        "fibra-italia-mcp"
      ],
      "env": {
        "FIBRA_ITALIA_INSTITUTIONAL_ONLY": "0"
      }
    }
  }
}
```

Per un checkout locale:

```json
{
  "mcpServers": {
    "fibra-italia": {
      "command": "uv",
      "args": [
        "--directory",
        "/percorso/a/fibra-italia-mcp",
        "run",
        "fibra-italia-mcp"
      ]
    }
  }
}
```

### Variabili d'ambiente / Environment Variables

| Variabile | Default | Descrizione |
|---|---|---|
| `FIBRA_ITALIA_CACHE_DIR` | `$XDG_CACHE_HOME/fibra-italia-mcp` (fallback `~/.cache/fibra-italia-mcp`) | Directory locale (permessi `0700`, file `0600`) per la cache su disco dei dataset istituzionali (ISTAT 7 giorni; AGCOM/Connetti/BUL 24 ore con fallback *stale-if-error*). Le verifiche civiche AGCOM Visura 20m e Aruba utilizzano inoltre una cache in memoria TTL-LRU limitata (`maxsize=256`, TTL 15 minuti) che memorizza solo esiti `ok` e `not_found` (mai errori transitori). |
| `FIBRA_ITALIA_INSTITUTIONAL_ONLY` | `0` | Se impostata a `1`, `true` o `yes` (case-insensitive), disabilita globalmente le chiamate live commerciali (Aruba), utilizzando esclusivamente fonti istituzionali (**ISTAT + AGCOM + Connetti** per le verifiche civiche, più **Infratel BUL** per la copertura comunale in `get_municipality_coverage`). |
| `FIBRA_ITALIA_DEBUG` | `0` | Se impostata a `1`, `true` o `yes` (case-insensitive), abilita log `DEBUG` e dettagli diagnostici su `stderr` in tutti i moduli (di default livello `WARNING`: gli indirizzi degli utenti non vengono loggati e `stdout` trasporta solo frame MCP JSON-RPC). |

---

## Documentazione dei Tool MCP / Tool Reference

Entrambi i tool serializzano la risposta Pydantic tramite `model_dump(mode="json")`: **tutti i campi dello schema vengono sempre emessi** (con `null`, `[]` o `{}` quando non valorizzati).

### Stati di risposta, stati delle fonti e disambiguazione

- **`ResponseStatus`** (campo top-level `status` in entrambi i tool):
  - `"ok"`: comune risolto e interrogazione completata (eventuali errori o esclusioni delle singole fonti sono isolati nei rispettivi oggetti fonte).
  - `"ambiguous"`: più comuni omonimi trovati; `municipality` è `null` e `disambiguation_candidates` contiene l'elenco completo dei candidati.
  - `"not_found"`: comune non trovato nell'anagrafica ISTAT (es. frazione o nome inesistente).
  - `"invalid_input"`: parametri obbligatori vuoti oppure numero civico mancante/non valido in `check_address_fiber`.
  - `"error"`: errore nel caricamento dell'anagrafica ISTAT necessaria alla risoluzione del comune.
- **`SourceStatus`** (campo `status` di ogni `CivicSourceResult` e di `agcom` / `connetti` / `bul`):
  - `"ok"` | `"not_found"` | `"error"` | `"skipped"`.
  - **Nota su `"skipped"`**: disattivare la verifica live Aruba (`include_live_check=false` oppure `FIBRA_ITALIA_INSTITUTIONAL_ONLY=1`) o i dettagli BUL (`include_bul_details=false`) **non omette** il relativo oggetto dal JSON, ma lo emette con `status: "skipped"` e un messaggio esplicativo in `caveats`.
- **Schema di ciascun elemento in `disambiguation_candidates`** (`DisambiguationCandidate`):
  - `comune`, `provincia`, `sigla_provincia`, `regione`, `codice_istat`, `codice_catastale`.

---

### 1. `check_address_fiber`

Verifica la copertura fibra reale per uno specifico indirizzo italiano.

**Parametri:**

| Parametro | Tipo | Obbligatorio | Descrizione |
|---|---|---|---|
| `comune` | `string` | Sì | Nome del comune amministrativo (non frazione, es. `"Venezia"` invece di `"Mestre"`), codice ISTAT a 6 cifre (inclusi codici storici Sardegna pre-2026 es. `"090047"`), oppure codice catastale (es. `"F205"`). |
| `indirizzo` | `string` | Sì | Nome della via/piazza (es. `"Via Torino"`). Supporta il civico inline sia dopo virgola (`"Via 20 Settembre, 14"`) sia in coda senza virgola (`"Via 20 Settembre 14"`, rifiutando invece in modo sicuro indirizzi come `"Via 20 Settembre"` privi di civico finale). Rimuove automaticamente eventuali qualificatori interni in coda (`int.`, `interno`, `scala`, `sc.`, `piano`, `p.no`, `palazzina`, `pal.`, `edificio`, `ed.`, `blocco`), riportandoli in `query.unit_info`. |
| `civico` | `string \| null` | No* | Numero civico con eventuali esponenti o colori (`"2"`, `"2/A"`, `"2 bis"`, `"10 rosso"`, `"snc"`). Eventuali qualificatori interni in coda (es. `"14 int. 3"`) vengono rimossi automaticamente e riportati in `query.unit_info`. *Obbligatorio se non estraibile in modo univoco da `indirizzo`; in caso contrario il tool restituisce `status: "invalid_input"`. |
| `provincia` | `string \| null` | No | Sigla provincia a 2 lettere (`"MI"`, `"BG"`) o nome esteso per disambiguare comuni omonimi (es. `"Castro"`). |
| `include_live_check` | `boolean` | No (`true`) | Se `false`, salta la verifica commerciale live Aruba (emettendo `sources.aruba_live.status: "skipped"`) e usa solo AGCOM Visura 20m + Connetti PNRR. |

**Semantica del verdetto (`verdict`):**

- `ftth_available`: `"yes"` | `"planned"` | `"no"` | `"unknown"`
- `real_sellable_ftth`:
  - `true`: FTTH realmente vendibile al civico esatto secondo la verifica commerciale live.
  - `false`: la verifica live esclude FTTH al civico esatto (anche se la cella AGCOM 20m adiacente riporta FTTH).
  - `null`: verifica commerciale live saltata, non disponibile o civico non presente nei sistemi commerciali; il verdetto si basa sulle fonti istituzionali.
- `confidence`:
  - `"high"`: assegnata solo con verifica commerciale live conclusiva corroborata da una fonte istituzionale: `live="available"` confermato da AGCOM 20m (`available`) oppure da Connetti PNRR (`available`, anche se la griglia AGCOM 20m è in ritardo di aggiornamento), oppure `live="unavailable"` confermato da AGCOM 20m (`unavailable`, senza Connetti PNRR `available` in conflitto) o da Connetti PNRR (`planned`) in assenza di una cella AGCOM 20m `available` in conflitto. I verdetti privi di verifica commerciale live sono sempre limitati al massimo a `"medium"` anche quando AGCOM e Connetti concordano.
  - `"medium"`: singola fonte conclusiva, verdetto solo istituzionale (senza verifica live), oppure discrepanza controllata tra griglia AGCOM 20m e verifica live.
  - `"low"`: conflitto tra Connetti PNRR `Vendibile`/`Connesso` e verifica live non-FTTH, sola cancellazione/esclusione PNRR in assenza di verifica live e dati AGCOM 20m, oppure nessuna fonte trovata per l'indirizzo.
- `best_technology`: `"FTTH"` | `"FTTC"` | `"FWA"` | `"NONE"` | `"UNKNOWN"`
- `wholesalers`: elenco normalizzato degli operatori wholesale FTTH attivi (es. `["FiberCop", "Open Fiber"]`; AGCOM può emettere anche `"Fastweb"` o altri operatori FTTH); sempre vuoto quando `ftth_available != "yes"`.

**Schema completo di `sources.<nome>` (`CivicSourceResult`):**

Ogni fonte in `sources` (`aruba_live`, `agcom_visura_20m`, `connetti_pnrr_1g`) serializza sempre tutti i 18 campi di `CivicSourceResult`:
`source`, `source_kind`, `status`, `ftth_status`, `best_technology`, `wholesalers`, `planned_operator`, `max_download_mbps`, `max_upload_mbps`, `estimated_download_mbps`, `estimated_upload_mbps`, `egon_id`, `grid_20m_id`, `coordinates`, `data_date`, `error`, `caveats`, `details`.

**Esempio di risposta completa (`Milano, Via Torino, 2`, payload serializzato da `model_dump(mode="json")`):**

```json
{
  "status": "ok",
  "query": {
    "comune": "Milano",
    "indirizzo": "Via Torino",
    "civico": "2",
    "provincia": null,
    "include_live_check": true,
    "parsed_street": "Via Torino",
    "parsed_civico": "2"
  },
  "municipality": {
    "codice_istat": "015146",
    "pro_com_unpadded": "15146",
    "comune": "Milano",
    "provincia": "Milano",
    "sigla_provincia": "MI",
    "regione": "Lombardia",
    "codice_regione": "03",
    "codice_catastale": "F205"
  },
  "disambiguation_candidates": [],
  "verdict": {
    "ftth_available": "yes",
    "real_sellable_ftth": true,
    "confidence": "high",
    "best_technology": "FTTH",
    "wholesalers": ["FiberCop", "Open Fiber"],
    "planned_operator": null,
    "max_download_mbps": 10000.0,
    "max_upload_mbps": 2500.0,
    "estimated_download_mbps": null,
    "estimated_upload_mbps": null,
    "egon_id": "380100004404475",
    "agcom_grid_20m_id": "20MN2483800E4257380",
    "coordinates": {
      "lat": 45.46351962,
      "lon": 9.18786496
    },
    "caveats": []
  },
  "sources": {
    "aruba_live": {
      "source": "aruba_live",
      "source_kind": "live_commercial",
      "status": "ok",
      "ftth_status": "available",
      "best_technology": "FTTH",
      "wholesalers": ["Open Fiber"],
      "planned_operator": null,
      "max_download_mbps": 10000.0,
      "max_upload_mbps": 2500.0,
      "estimated_download_mbps": null,
      "estimated_upload_mbps": null,
      "egon_id": "380100004404475",
      "grid_20m_id": null,
      "coordinates": null,
      "data_date": null,
      "error": null,
      "caveats": [],
      "details": {
        "provider_code": "OF",
        "technology_code": "FTTH",
        "technology_variant_code": "OF_FTTH_A_B_2500",
        "cluster_technology_variant_code": null,
        "availability_area_code": "AB",
        "is_on_pianeta_fibra": false,
        "standard_download_mbps": 2500.0,
        "standard_upload_mbps": 1000.0,
        "optional_download_mbps": 10000.0,
        "available_addons": ["FIBER_ADDON_DOWNLOAD10G_UP2500"]
      }
    },
    "agcom_visura_20m": {
      "source": "agcom_visura_20m",
      "source_kind": "institutional_grid_20m",
      "status": "ok",
      "ftth_status": "available",
      "best_technology": "FTTH",
      "wholesalers": ["FiberCop", "Open Fiber"],
      "planned_operator": null,
      "max_download_mbps": 1000.0,
      "max_upload_mbps": null,
      "estimated_download_mbps": null,
      "estimated_upload_mbps": null,
      "egon_id": null,
      "grid_20m_id": "20MN2483800E4257380",
      "coordinates": {
        "lat": 45.46351962,
        "lon": 9.18786496
      },
      "data_date": "05/10/2026",
      "error": null,
      "caveats": [],
      "details": {
        "secondary_non_ftth_tech": "FTTC",
        "fttc_best": "200M",
        "ftth_best": "1G",
        "fwa_count": 2,
        "mobile_4g_count": 4,
        "mobile_5g_count": 4,
        "mobile_5gdss_count": 2,
        "speed_down_exp_text": "1 Giga",
        "tipologia": "FTTH",
        "vdsl_wholesalers": ["FiberCop"]
      }
    },
    "connetti_pnrr_1g": {
      "source": "connetti_pnrr_1g",
      "source_kind": "pnrr_plan",
      "status": "not_found",
      "ftth_status": "unknown",
      "best_technology": "UNKNOWN",
      "wholesalers": [],
      "planned_operator": null,
      "max_download_mbps": null,
      "max_upload_mbps": null,
      "estimated_download_mbps": null,
      "estimated_upload_mbps": null,
      "egon_id": null,
      "grid_20m_id": null,
      "coordinates": null,
      "data_date": null,
      "error": null,
      "caveats": [],
      "details": {}
    }
  },
  "caveats": []
}
```

### 2. `get_municipality_coverage`

Restituisce le percentuali ufficiali di copertura FTTH e l'avanzamento dei piani pubblici per un comune italiano.

**Parametri:**

| Parametro | Tipo | Obbligatorio | Descrizione |
|---|---|---|---|
| `comune` | `string` | Sì | Nome del comune, codice ISTAT a 6 cifre (inclusi codici storici Sardegna pre-2026 es. `"090047"` → Olbia 2026), o codice catastale. |
| `provincia` | `string \| null` | No | Sigla provincia o nome provincia per disambiguare omonimi. |
| `include_bul_details` | `boolean` | No (`true`) | Se `true`, include i dettagli comunali Infratel BUL aree bianche; se `false`, `bul` viene emesso con `status: "skipped"` e nota esplicativa in `caveats`. |

**Riferimento campi sempre serializzati (`model_dump(mode="json")`):**

- **`agcom`** (`AgcomMunicipalStats`): `status`, `ftth_coverage_desi_pct`, `ftth_coverage_20m_pct`, `desi_confidence`, `resident_households`, `ftth_households`, `postal_addresses`, `ftth_postal_addresses`, `grid_20m_cells`, `ftth_grid_20m_cells`, `data_date`, `dataset_title`, `error`, `caveats`, `details` (es. `ftth_households_20m`, `fttc_grid_20m_cells`).
- **`connetti`** (`ConnettiMunicipalStats`): `status`, `procom_2021`, `assigned_operator`, `lot_id`, `civici_total`, `civici_connessi`, `civici_in_esecuzione`, `civici_da_avviare`, `civici_annullati`, `completion_pct`, `data_date`, `error`, `caveats`, `details` (`connesso`, `attivo`, `in_progettazione`, `da_bando`).
- **`bul`** (`BulMunicipalStats`): `status`, `bul_city_id`, `fiber_status`, `fiber_plan_start`, `fiber_plan_end`, `fiber_actual_start`, `fiber_actual_end`, `fiber_operability_date`, `wireless_status`, `wireless_plan_start`, `wireless_plan_end`, `wireless_actual_start`, `wireless_actual_end`, `wireless_operability_date`, `pcn_status`, `error`, `caveats`, `details` (es. `people_data`, `fiber_all_status`, `wireless_all_status`).

**Esempio di risposta completa (`Zogno`, payload illustrativo serializzato da `model_dump(mode="json")`):**

```json
{
  "status": "ok",
  "query": {
    "comune": "Zogno",
    "provincia": null,
    "include_bul_details": true
  },
  "municipality": {
    "codice_istat": "016246",
    "pro_com_unpadded": "16246",
    "comune": "Zogno",
    "provincia": "Bergamo",
    "sigla_provincia": "BG",
    "regione": "Lombardia",
    "codice_regione": "03",
    "codice_catastale": "M184"
  },
  "disambiguation_candidates": [],
  "agcom": {
    "status": "ok",
    "ftth_coverage_desi_pct": 57.4,
    "ftth_coverage_20m_pct": 63.1,
    "desi_confidence": "Alta",
    "resident_households": 3850,
    "ftth_households": 2210,
    "postal_addresses": 2410,
    "ftth_postal_addresses": 1520,
    "grid_20m_cells": 1840,
    "ftth_grid_20m_cells": 1161,
    "data_date": "2026-09-30",
    "dataset_title": "Reportistica 260930 Comuni",
    "error": null,
    "caveats": [],
    "details": {
      "ftth_households_20m": 2430,
      "fttc_grid_20m_cells": 612
    }
  },
  "connetti": {
    "status": "ok",
    "procom_2021": "016246",
    "assigned_operator": "Open Fiber",
    "lot_id": "6",
    "civici_total": 142,
    "civici_connessi": 142,
    "civici_in_esecuzione": 0,
    "civici_da_avviare": 0,
    "civici_annullati": 5,
    "completion_pct": 100.0,
    "data_date": null,
    "error": null,
    "caveats": [],
    "details": {
      "connesso": 142,
      "attivo": 0,
      "in_progettazione": 0,
      "da_bando": 0
    }
  },
  "bul": {
    "status": "ok",
    "bul_city_id": "16246",
    "fiber_status": "terminato",
    "fiber_plan_start": "2020-01-01",
    "fiber_plan_end": "2021-12-31",
    "fiber_actual_start": "2020-03-15",
    "fiber_actual_end": "2022-06-30",
    "fiber_operability_date": "2022-09-15",
    "wireless_status": "terminato",
    "wireless_plan_start": "2020-06-01",
    "wireless_plan_end": "2021-06-30",
    "wireless_actual_start": "2020-07-01",
    "wireless_actual_end": "2021-09-30",
    "wireless_operability_date": "2021-11-10",
    "pcn_status": "Operativo",
    "error": null,
    "caveats": [],
    "details": {}
  },
  "caveats": []
}
```

---

## Fonti Dati, Attribuzione e Licenze / Data Sources & Licenses

I dataset istituzionali **non sono inclusi né ridistribuiti in questo repository**: vengono scaricati on-demand nella cache locale dell'utente al primo utilizzo.

| Fonte | Utilizzo | Licenza / Note |
|---|---|---|
| **ISTAT** — *Elenco dei comuni italiani* (`.xlsx`) | Anagrafica canonica comuni, codici ISTAT 2026 (inclusa riforma province Sardegna `112–119`), sigle provincia, codici catastali | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) — Istituto Nazionale di Statistica (ISTAT) |
| **AGCOM** — *Broadband Map / Reportistica Comuni & Visura 20m* | Copertura FTTH comunale ufficiale (DESI% e 20m%), visura civica multi-operatore su griglia 20m×20m | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) — Autorità per le Garanzie nelle Comunicazioni (AGCOM) |
| **Connetti Italia** — *Piano Italia a 1 Giga (PNRR)* | Avanzamento comunale e stato per singolo civico PNRR 1G (disponibile: `Vendibile`/`Connesso`; pianificato: `In esecuzione`, `In progettazione`, `Da bando`, `Attivo`; escluso/annullato: `Annullato` o `statoEsitoWalkin="Inesistente"`), lotti e operatori assegnatari | Riferimento istituzionale pubblico (`connetti.italia.it`, non ridistribuito nel repository) |
| **Infratel Italia** — *Banda Ultralarga (BUL)* | Avanzamento lavori comunali aree bianche (fibra, FWA wireless, PCN) — usato esclusivamente per la copertura comunale in `get_municipality_coverage` | API istituzionale pubblica (`bandaultralarga.italia.it`) |
| **Aruba Connectivity** | Verifica live di vendibilità commerciale FTTH/FTTC/FWA su civico esatto EGON | Endpoint pubblico commerciale; opzionale (`include_live_check=false` o `FIBRA_ITALIA_INSTITUTIONAL_ONLY=1`) |

---

## Non-Affiliazione, Termini d'Uso e Limiti di Affidabilità / Non-Affiliation & Caveats

- **Non-affiliazione**: questo progetto è uno strumento indipendente e **non è affiliato, sponsorizzato né approvato** da AGCOM, ISTAT, Infratel Italia, Dipartimento per la Trasformazione Digitale / Connetti Italia, Aruba S.p.A., Open Fiber, FiberCop o alcun operatore TLC.
- **Uso lecito e puntuale**: il server utilizza esclusivamente endpoint pubblici senza alcun aggiramento di CAPTCHA, WAF o portali autenticati. È progettato esclusivamente per **verifiche puntuali a ritmo umano** (non per scraping massivo o scansioni batch di migliaia di indirizzi). Per ambienti che richiedono sole fonti istituzionali, impostare `FIBRA_ITALIA_INSTITUTIONAL_ONLY=1`.
- **`KO tecnico` in fase di attivazione**: una risposta positiva (`real_sellable_ftth: true`) riflette la vendibilità nei database commerciali/istituzionali, ma non costituisce garanzia legale né contrattuale di attivazione (restano possibili impedimenti fisici in sede di sopralluogo/posa, es. tubazioni ostruite o permessi condominiali).
- **Incertezza spaziale della griglia AGCOM 20m×20m**: la Visura AGCOM mappa i civici su celle quadrate di 20×20 metri; un edificio adiacente nella stessa cella può risultare coperto in FTTH anche quando il civico richiesto è solo in FTTC. Il motore di consenso segnala esplicitamente questa discrepanza.
- **Finestra di manutenzione AGCOM**: `maps.agcom.it` può effettuare manutenzione notturna (`21:00–07:00 CET`); i dati comunali restano disponibili tramite cache locale *stale-if-error*, mentre eventuali errori della Visura 20m degradano in modo controllato senza bloccare le altre fonti.
- **Frazioni, riforma Sardegna 2026 e comuni fusi**: passare sempre il nome del **comune amministrativo** (es. `Venezia`, non `Mestre`; `Roma`, non `Ostia`). I codici ISTAT storici pre-2026 della Sardegna (es. `090047` per Olbia) vengono tradotti automaticamente ai codici 2026; per comuni fusi dopo il 2021 (es. `Setteville`), AGCOM restituisce la copertura 2026 mentre Connetti/BUL segnalano correttamente `not_found`.

---

## Sviluppo e Test / Development & Testing

```bash
# Installa dipendenze di sviluppo
uv sync --extra dev

# Suite unit e protocollo MCP offline (zero rete live)
uv run pytest -m "not live"

# Test di integrazione live end-to-end contro gli endpoint reali (opt-in)
RUN_LIVE_TESTS=1 uv run pytest -m live -v

# Linting (ruff) e build pacchetto (sdist + wheel)
uv run ruff check src tests
uv build
```

## Licenza / License

Distribuito con licenza **MIT** — vedi [LICENSE](LICENSE).
