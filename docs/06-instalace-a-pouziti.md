# Instalace a používání

Local, project-scoped and session-scoped memory for Claude Code and Codex.
Windows installer · Python standard library · SQLite FTS5 · stdio MCP

Vlastní lokální paměť pro práci v **Claude Code a Codexu**. Program ukládá
události přes hooky a nabízí hledání i strukturované poznámky přes MCP server
`project-memory`. Není to oficiální produkt Anthropic ani OpenAI a není to
balíček pro jejich plugin marketplace. Verze **1.8.2**.

**Tento repozitář obsahuje pouze program a syntetické testy. Neobsahuje žádné
uživatelské konverzace, databáze paměti, účty ani přihlašovací údaje.**

## Instalace na jiný počítač

Podporovaný instalátor: **Windows 11**, PowerShell, **Python 3.11+** a Git for
Windows dostupné v PATH. Místně ověřeno na Pythonu 3.13; CI testuje 3.11 a 3.13.
Claude Code / Codex musí být již nainstalované a přihlášené zvlášť. Je potřeba
verze hosta podporující použitá MCP a hook rozhraní; kompatibilita všech verzí
desktop aplikací není garantována. macOS/Linux instalátor zatím není podporován.

1. Stáhni **local-project-memory-v1.8.2.zip** z [vydání v1.8.2](https://github.com/Terms4Ever/local-project-memory/releases/tag/v1.8.2)
   a rozbal ho. Jeho SHA-256 je v přiloženém SHA256SUMS.txt. Pro vývoj lze
   repozitář naklonovat. Program nestahuje ani nepřenáší tvoje staré záznamy.
2. Pokud chceš přenést i starou paměť, proveď **nejdřív obnovu zálohy** podle
   [návodu k přenosu](TRANSFER.md). Jinak začni s prázdnou databází.
3. V rozbalené složce spusť jednorázově v PowerShellu:

   ```powershell
   py install.py --host both
   py memory.py check
   ```

   Jen Claude: `py install.py --host claude`. Jen Codex: `py install.py --host codex`.
   Alternativně `./install.ps1 -HostApp both`, pokud místní politika dovoluje
   spouštění PowerShell skriptů. Není potřeba administrátor ani změna politiky.
   Pokud nemáš příkaz `py`, použij `python` s Pythonem 3.11 nebo novějším.
   Pro obnovu výpadků z místních přepisů přidej `--enable-reconciliation`.
   Při aktualizaci existující databáze postupuj podle dokumentu
   [Nasazení a vydání](02-nasazeni.md), včetně zálohy a převodu indexu.

4. Pro Codex musí být nové hooky **důvěryhodné/povolené**. Instalátor je sám
   neschvaluje. Postup ověření je níže. Pouhé připojení MCP nedokazuje, že se
   automaticky ukládají události.
5. Otevři nový lokální chat. Pokud host drží staré MCP připojení, aplikaci znovu
   otevři. V chatu napiš:

   > Ověř project-memory, jeho verzi a MEMORY_SCOPE. Ukaž, jestli používáš paměť
   > projektu, nebo session. Zkontroluj čekající události a chyby. Před prací
   > vyhledej související rozhodnutí a po práci ulož stručné předání se zdrojem.

Očekávaná verze: **1.8.2**. Ukládání/hledání nevyžaduje model, API klíč, Chroma
ani vzdálenou databázi. Samotný Claude/Codex však dál používá svého poskytovatele
modelu; kontext předaný modelu není „offline AI“.

### Co instalátor změní

Program zkopíruje do `%USERPROFILE%\.project-memory\app`. Databáze a fronty
jsou ve `%USERPROFILE%\.project-memory`, mimo tento repozitář.

Podle volby hosta přidá vlastní položky do:

| Host | Konfigurace |
| --- | --- |
| Claude | `%USERPROFILE%\.claude\settings.json`, `%USERPROFILE%\.claude.json` |
| Codex | `%USERPROFILE%\.codex\hooks.json`, `%USERPROFILE%\.codex\config.toml` |

Původní nastavení, cizí hooky a pluginy zachová. Před změnami konfigurace vytvoří
zálohy a manifest v `config-backups`. Souběžnou změnu konfigurace nebo jiný již
existující server stejného jména odmítne. Konfigurace s nestandardním profilem,
`CLAUDE_CONFIG_DIR` či `CODEX_HOME` nejsou automaticky rozpoznány; instalátor
používá výše uvedené výchozí cesty. Vzdálené/cloudové sessions nepokrývá.

### Ověření Codexu

Pokud je k dispozici CLI `codex` v PATH, lze bez modelového požadavku ověřit
MCP i skutečné načtení hooků:

```powershell
py verify_codex.py
```

Očekává se pět našich hooků `enabled=true`, `trusted=trusted`, žádné chyby a MCP
server verze 1.8.2. Pokud hooky nejsou důvěryhodné, nejprve zkontroluj jejich
příkazy a program. Po této kontrole je lze schválit:

```powershell
py verify_codex.py --trust-reviewed-hooks --manifest "CESTA_K_MANIFESTU_Z_INSTALACE"
```

Pomocník schvaluje pouze příkazy této instalace a zazálohuje změnu důvěry.
Parametr manifest aktualizuje hash pro případný návrat. Pokud daná verze Codexu
nepodporuje discovery API nebo nemáš CLI v PATH, tato kontrola selže: nepovažuj
automatické ukládání za ověřené, dokud host skutečně nespustí hook.

Přímá kontrola nainstalovaných příkazů a MCP:

```powershell
py verify_session.py --host both
```

Pro jeden host použij `--host claude` nebo `--host codex`. Kontrola vytvoří malé
diagnostické session záznamy s náhodnými ID. Nenahrazuje ověření, že host hooky
opravdu vyvolává při běžném chatu. Výsledky ukládá místně, nikoli do repozitáře.

## Jak se odděluje paměť

- **Git projekt:** skutečná cesta společné Git databáze. Worktrees sdílejí
  poznatky; nezávislé klony ne. Větev/commit jsou metadata záznamu, nikoli důkaz,
  že je změna jiného chatu již začleněná.
- **Registrovaná složka bez Gitu:** kořen a jeho podadresáře sdílejí paměť.
  Registrace: `py memory.py register "C:\work\my-project"`.
- **Bez rozpoznaného projektu:** vlastní paměť podle hosta + session/thread ID,
  i když dva chaty používají stejnou technickou pracovní složku. Stejná session
  pokračuje ve své paměti; nový chat s novým ID ji automaticky nepřebírá.
- **Připojení projektu:** staré session záznamy se automaticky neslučují.
- **Chybějící identita:** bez cwd i bez platného session ID se zápis odmítne.

Host neposkytuje jednotný spolehlivý příznak „přiřazená složka v UI“. Proto je
pro společnou paměť ne-Git složky nutná výslovná registrace. Git se pozná sám.

Hook vkládá `MEMORY_SCOPE`. Agent má tyto hodnoty předat do **každého** nástroje:
`project_memory_context`, `project_memory_search`, `project_memory_read`,
`project_memory_remember`, `project_memory_status`. Například session bez složky:

```json
{"scope":"session","platform":"codex","session_id":"ID_Z_HOOKU","query":"rozhodnutí"}
```

Nástroje odmítnou číst či nahradit ID z jiné zvolené paměti. Rozdělení není
bezpečnostní bariéra mezi uživateli počítače: lokální proces má přístup ke své
databázi a agent může výslovně vybrat jinou známou scope. Starší API s pouhým
cwd zůstává výslovným přístupem k projektové paměti.

## Spolehlivost a limity

Hooky zachycují SessionStart, UserPromptSubmit, PostToolUse, Stop, SubagentStop
a v Claude také PostToolUseFailure. Událost se nejdřív atomicky zapíše do diskové
fronty. SQLite používá WAL, FULL synchronizaci a transakce. Následující hook
zkouší čekající události znovu; chyby se zachovají ve `failed` a jsou viditelné
ve statusu. Není to běžící monitorovací služba a plný disk stále způsobí chybu.

**Samostatná AI služba na pozadí neběží.** Rozhodnutí a předání ukládá agent přes
remember. Od 1.5.0 Claude Stop jednou vyžádá chybějící předání po použití nástrojů;
status rozlišuje requested, saved a not_confirmed v handoff_checks. Od 1.5.1
potvrzení vychází také z databáze, zatímco handoff_sessions ukazuje samostatně
čerstvost a důvod poslední kontroly. Práce na pozadí dovoluje průběžné předání
bez čekání na výsledek úloh, s desetiminutovým odstupem od existující poznámky.
Nová výzva může přijít až v dalším pracovním kroku. Jde o další
pokračování Clauda, které může spotřebovat tokeny. Surové události lze vyhledat
i bez těchto poznámek. Fulltext je
lexikální, kontext omezený a záznamy mohou zastarat. Paměť nezaručuje správné
chování modelu ani úplné zapamatování všech detailů. Není synchronizace mezi PC.

Filtr citlivých hodnot je pouze částečný. Databáze a zálohy mohou obsahovat
soukromé informace a nejsou šifrované tímto programem. **Nikdy je necommituj.**
Výchozí `.gitignore` pomáhá, nenahrazuje kontrolu obsahu před publikací.
Případný dříve instalovaný claude-mem zůstává zapnutý; jeho vlastní vkládání
kontextu ani izolace se touto instalací nemění.

## Záloha, přenos, návrat

```powershell
py memory.py backup
py memory.py check
py memory.py replay
```

Backup používá SQLite backup API včetně WAL. Nekopíruj pouze živý `.sqlite3`
soubor. [Přenos na druhý počítač a mapování složek](TRANSFER.md).
Import existujícího claude-mem: [návod](TRANSFER.md#import-z-claude-mem).

Návrat konfigurace: `py install.py --rollback "CESTA_K_MANIFESTU"`. Odmítne
přepsat pozdější uživatelské změny; pak je nutné selektivně odstranit pouze
vlastní položky. Databázi nemaže. Před aktualizací zálohuj také adresář `app`;
instalátor kopie programu aktualizuje, manifest obnovuje pouze konfiguraci.

## Vývoj a testy

```powershell
py -m unittest -v test_memory test_portability
```

Žádné externí Python balíčky. Testy používají dočasné uživatele, složky a
syntetické databáze; nevyžadují účty ani model. CI běží na Windows s Pythonem
3.11 a 3.13. Testy pokrývají izolaci, worktrees, souběžné zápisy, přerušení
transakce, replay, MCP, instalaci/rollback a přenos se změnou cest.

Rozhraní hostů: [Claude hooks](https://code.claude.com/docs/en/hooks),
[Claude MCP](https://code.claude.com/docs/en/mcp). Codex discovery pomocník je
ověřován proti skutečnému místnímu `codex app-server` a může vyžadovat úpravu
při změně jeho rozhraní.

## Čtení dlouhých záznamů

project_memory_read vrací standardně nejvýše 8 000 znaků na záznam, celkem
nejvýše 24 000 znaků na volání. Pole total_chars udává celou délku; pokud
next_offset není null, pokračuj stejným ID a offset=next_offset. Parametr
limit lze nastavit od 1 do 24 000. Otisk content_sha256 platí pro celý
exportovaný text, nikoli jen pro aktuální stránku.

Výchozí view=body čte úplný uložený text. view=source čte všechny původní
položky importovaného řádku, stále s filtrací přihlašovacích údajů při
předání modelu. Nefiltrovaný originál zůstává soukromě v databázi.
Pole truncated nadále znamená neopravený starší záznam, nikoli stránkování.
Po aktualizaci spusť nové připojení MCP, aby host načetl nové parametry čtení.

## Denní zálohy a obnova od verze 1.5.5

Při prvním použití paměti v daný místní den spustí hook na pozadí příkaz
`py memory.py daily-backup`. Stejný příkaz lze spustit ručně v adresáři app.
V den bez aktivity nevzniká automatická kopie. Instalátor vytvoří soubor
`%USERPROFILE%\.project-memory\daily-backup.json` s hodnotou `{"enabled":true}`.
Volba `false` vypíná automatické spouštění pro oba hosty. Další instalace respektuje
existující nastavení. Každý profil má svou databázi i vlastní kopie.

V adresáři `backups/daily` je sedm posledních kopií ve tvaru YYYY-MM-DD.sqlite3.
Počítejte s místem až na osm databází během střídání. Před vyřazením starší
kopie se ověřuje integrita a cizí klíče nové kopie. Ruční zálohy z příkazu
`py memory.py backup` mají vlastní umístění a zůstávají zachované.
Pole daily_backup ve výstupu project_memory_status ukazuje poslední výsledek.
Při selhání se další pokus spustí při aktivitě nejdříve za hodinu. Pro obnovu
vyberte platnou kopii a použijte postup v [návodu k přenosu](TRANSFER.md).

Opravu lze uložit jako `kind=correction`. Při obnově mají přednost novější
poznámky. Pokusy s neplatným typem či prázdným textem se po opakovaném
selhání přesunou do transcript-rejected. Počet hlásí transcript_rejected.
Příčinu zkontrolujte v diagnostice a opravenou poznámku uložte znovu.
Při dočasném zamčení souboru se přístup opakuje. Nedokončené zápisy starší
než hodina hlásí interrupted_writes. Další průchod fronty nebo `py memory.py replay`
dokončí čitelné události a uloží původní soubory včetně prázdných do interrupted.
Poškozené soubory zůstanou ve failed ke kontrole.

## Návrat k úkolu a opravy v 1.6.0

Ve správné složce projektu napište například „Pokračujeme na 4321“, „Mantis
4321“ nebo samotné „4321“. Paměť vybere poslední aktivní předání a podle dostupnosti
první zaznamenané zadání, další pokyn, rozhodnutí a opravy. Číslo v názvu
má přednost před vedlejší zmínkou v textu. Staré zápisy se hledají podle
textu, proto může chybět dřívější požadavek bez čísla. Uložte číslo do předání.
Když chybí podklady ve zvoleném projektu, zkontrolujte otevřenou složku.
V samostatném chatu se vyhledává jen jeho historie. Přímý přístup k serveru
Mantisu není potřeba. Jednotlivé zmínky o nasazení či testech je třeba přečíst
a ověřit proti aktuálním dokladům.

„Zapamatuj si, že před exportem máme ověřit kódování, protože příjemce používá
starší systém.“ Takový přímý pokyn na začátku zprávy se během zpracování uloží
jako připomínka. V podobném požadavku použijte stejné klíčové slovo, například
„exportem“. Připomínky jsou historické údaje a samy neudělují oprávnění.
Pokud uživatel poskytl důvod nebo určil situaci, může je agent při zápisu
oddělit. Rozpoznání volně formulovaných oprav vyžaduje úsudek agenta.

Volitelné parametry nástrojů MCP jsou společné pro obě aplikace po instalaci
a načtení nového připojení. Bez zadání zůstávají prázdné.

- `task_id` je kladné celé číslo nejvýše o devíti číslicích. V project_memory_remember
  označí název poznámky, v project_memory_context vybere úkol a v project_memory_search
  omezí hledání. Pro celý úkol zadejte query jako prázdný řetězec. Pole reference_ids
  ukazuje na záznamy o souborech, testech, commitu, nasazení a zbývající práci.
  Celé znění načte project_memory_read. Vyhledávání má omezený počet výsledků.
- `applies_when` obsahuje klíčová slova pro připomenutí, `reason` vysvětluje důvod.
  Používají se v project_memory_remember pro druh correction nebo preference.
  Jinak se hledají slova v názvu a obsahu. Při opravě starého pokynu použijte
  supersedes s jeho ID. Obecnou zkušenost uložte bez čísla úkolu.

Propojení původně registrované složky po přechodu na Git je místní a volitelné.
Ve složce aplikace použijte `py memory.py link-folder "C:\work\projekt"` s přesným
kořenem původní registrace. Zkontrolujte visible_project_ids příkazem
`py memory.py status "C:\work\projekt"`. Zrušení provede
`py memory.py unlink-folder "C:\work\projekt"`. Po zrušení se zobrazí jen Git historie.
Předání do jiné instalace vyžaduje samostatné nastavení na cílovém PC.

## Opakování neúspěšného zápisu v 1.6.1

Nástroj project_memory_remember používá pro aplikaci pole platform ze
zobrazeného MEMORY_SCOPE (codex nebo claude). Kladné celé číslo Mantisu patří
do task_id. Při práci bez čísla pole vynechte. Pokud aplikace oznámí chybu,
opravte chybná pole a při opakování téhož zápisu zachovejte request_id.

Instalace pro oba hosty probíhá stejně jako dosud. Při zapnutém doplňování
z přepisů (přepínač --enable-reconciliation) obnova kontroluje úspěšný zápis
i pro dříve odloženou neplatnou poznámku. Při přesné shodě se zpracování
uzavře a počty ve stavu paměti se upraví. Při neshodě zůstávají podklady
k prohlédnutí. Starší hlášení MCP bez otisku zkontrolujte podle původního
požadavku a skutečně uložené poznámky. U nových hlášení slouží otisk
k přiřazení chyby bez ukládání textu poznámky do diagnostiky.

## Přehledy práce v 1.7.0

Po instalaci otevřete nové připojení. Obě aplikace mají stejný nástroj
`project_memory_report`. Příklady zadání do chatu:

- „Co mám rozdělané v tomto projektu a co je další krok?“
- „Připrav poradu za posledních sedm dní ze všech registrovaných projektů.“
- „Ověř aktuálnost podkladů k Mantisu 4321. Uveď soubory a změny revize.“

Příklady v rozbalené složce nebo v adresáři app (tečka značí aktuální složku):

```powershell
py memory.py report "C:\work\projekt" open --text
py memory.py report . meeting --all-registered --days 7 --text
py memory.py report "C:\work\projekt" freshness --task-id 4321
py memory.py report "C:\work\projekt" freshness --note-id 42
```

Parametry MCP mají v příkazové řádce místo podtržítek pomlčky a předponu --.
Rozsah přebírá nástroj z MEMORY_SCOPE. V CLI zadejte existující složku projektu.

- Povinný `mode` je open pro rozdělané a neurčené úkoly, meeting pro poradu,
  freshness pro ověření podkladů. V CLI je režim druhým pozičním argumentem.
- Výchozí `all_registered=false` drží jeden projekt nebo chat. Hodnota true
  sestaví přehled z výslovně registrovaných místních kořenů. Samostatné chaty
  zůstávají mimo tento souhrn. Nedostupné cesty jsou v poli skipped.
- `days` volí 1 až 366 místních kalendářních dnů včetně koncového dne
  `end_date` ve tvaru YYYY-MM-DD. Pro poradu je výchozích sedm dní včetně
  dneška. Pro dnešek zadejte 1. U ostatních režimů se období nepoužívá.
- Volitelný `task_id` zúží výběr na jeden Mantis. Volitelný `note_id`
  ověří konkrétní poznámku v režimu freshness jednoho projektu či chatu.
- `limit` je 1 až 50 záznamů, výchozí 20, `offset` je od nuly.
  Další stránka začíná na next_offset. Volba CLI `--text` vypíše český
  přehled. Výchozí JSON obsahuje také podklady, ID a konkrétní zjištění.

Pro přesné předání přidejte do `project_memory_remember` při kind=handoff
volitelný objekt `work`. Všechna jeho pole jsou volitelná. Bez něj se vyhodnocuje
dosavadní text a místní podklady. Příklad části požadavku:

```json
{"task_id":4321,"kind":"handoff","title":"Export faktur","text":"Výsledek místní kontroly.",
 "work":{"status":"waiting","summary":"Export prošel zkouškou.",
 "waiting_for":"Potvrzení kolegy","next_step":"Ověřit import","files":["src/export.py"]}}
```

- `status` může být open (rozpracováno), waiting (čekání), decision (rozhodnutí),
  ready (k předání), done (hotovo) nebo unknown (ověřit). Bez stavu se použijí
  další pole či zřetelné výrazy v textu. Starší volný text může být nepřesný.
- `summary` je krátký výsledek, `next_step` další krok, `waiting_for` na koho
  nebo co se čeká a `decision_needed` otázka k rozhodnutí. `key` je stálý název
  práce bez čísla Mantisu. Jednotlivá textová pole mají nejvýše 500 znaků.
- `files` je až deset cest relativních ke kořeni projektu. Bez nich se zkusí
  rozpoznat cesty v poznámce. U samostatného chatu bez kořene jsou neověřené.

Novější datovaný řádek s odkazem na úkol v docs/00-stav-projektu.md
má přednost před starší poznámkou. Zpracuje se první MiB souboru, zápisy
stejného data mají být od nejnovějšího. Předání bez jednoznačného čísla
může zůstat samostatné. Zobrazené ID a řádky slouží k dohledání plného zdroje.
Souhrn porady je podklad pro další formulaci. Před sdílením zkontrolujte
citlivé údaje.

Kontrola upozorní na stáří od 30 dnů, změnu obsahu podle času souboru,
nedostupné soubory, novější poznámky, odlišnou větev či revizi Gitu
a pozdější commit dotčeného souboru. U SVN porovná jednoznačnou zmínku rN
se základní revizí souboru v místním wc.db. Stav bez zjištěného rozdílu
se vztahuje jen k provedeným kontrolám. Aktuální stav v Mantisu, na vzdáleném
serveru a u zákazníka ověřte samostatně. Při návratu k číslu úkolu proběhne
lehká kontrola předání, podrobnou kontrolu revizí spouští report.

## Přechod na 1.8.0 a místo na disku

První instalace přes install.py založí formát 4. Při aktualizaci stávající
instalace ukončete ostatní zápisy, zazálohujte adresář app a před převodem
vytvořte samostatnou kopii databáze. Pro oba hosty použijte v rozbalené složce:

```powershell
py memory.py backup
py install.py --host both --enable-reconciliation
py memory.py compact
py memory.py check
py memory.py daily-backup
py verify_codex.py
```

Otevřete nové připojení v obou aplikacích. Příkaz compact je jednorázový
převod starší paměti. Při přerušení ho lze zopakovat. Závěrečné uvolnění místa
může na chvíli pozdržet zápisy. Předem zajistěte místo podle dokumentu 02.
Při problému ověřte stav a zpracujte čekající události příkazem replay.

Ve formátu 4 se výstupy typu event od 4 096 bajtů komprimují při úspoře
větší než 128 bajtů. Shodné výstupy dostanou stejný odkaz na obsah.
Tyto prahy jsou součást programu, platí pro oba hosty. Ve výstupu
project_memory_status jsou schema a storage s počtem jedinečných výstupů
a velikostmi. Celkový soubor obsahuje také vyhledávací index a ostatní tabulky.
Záznamy s odkazem zobrazí v úplnosti program od verze 1.8.0. Před použitím starší
aplikace spusťte v 1.8.2 při zastavených zápisech `py memory.py expand` a
`py memory.py check`. Výsledkem musí být schéma 3.

Denní kopie ve formátu 4 je v backups/daily jako YYYY-MM-DD.sqlite3.gz.
Záloha drží jeden konzistentní snímek i při souběžném zápisu. Před zveřejněním
se ověří databáze a porovná SHA-256 originálu s rozbaleným obsahem. Starší
formát používá příponu .sqlite3. Oba formáty se počítají společně za sedm dní
používání. Během převodu může ve stejný den existovat i původní kopie.
Ruční příkaz backup stále vytváří SQLite soubor. Při obnově použijte transfer.py
z této verze a prázdnou cílovou složku. Záloha může obsahovat soukromé údaje.

## Předání a oprava starších pokusů ve verzi 1.8.1

Číslo Mantisu task_id lze zadat jako kladné celé číslo nebo text z jedné
až devíti číslic 0 až 9. Například 4321, "4321" a "004321" mají stejný
význam. Nula, mezery, znaménka, desetinná čísla a názvy práce jsou neplatné.
Bez čísla pole vynechte. Pro vlastní název práce slouží work.key.

V project_memory_remember u kind=handoff lze použít i tyto hodnoty work.status.
Původní názvy nadále platí. Bez zadání se stav vyhodnotí z předání jako dosud.

| Vstup | Uložený stav |
|---|---|
| completed, finished | done (hotovo) |
| in_progress | open (rozpracováno) |
| pending, blocked | waiting (čekání) |
| ready_for_handoff | ready (k předání) |
| needs_decision | decision (k rozhodnutí) |

Pokud zápis předání selže, MCP vrátí chybu s pokynem k opravě. Při shodě
aplikace, projektu, chatu a aktuálního zadání může Stop vyžádat ještě jeden
pokus. Zůstane-li chyba, oznamte ji. U stejného zápisu zachovejte request_id.
Složka handoff-alerts uchovává místní značku proti opakování. Běžné poznámky
a úspěšně uložená předání tuto výzvu nepotřebují.

Po záloze databáze a adresáře transcript-rejected lze v adresáři app zkontrolovat
starší odmítnutá předání na tomto počítači. Příkazy jsou společné pro obě aplikace.

```powershell
py memory.py repair-handoffs
py memory.py repair-handoffs --apply
py memory.py repair-handoffs
```

První průchod ukazuje odhad (restore), shodné zápisy (confirmed) a případy
k posouzení (review). Předání přidává až --apply. Pole restored potvrzuje
počet vložených poznámek. Platný pokus vyžaduje doloženou chybu čísla či
stavu, původní otisk, request_id, chat, čas a shodný projekt. Nahrazení
jiného předání touto cestou není povolené. Úspěšné podklady jsou v
transcript-resolved, konfliktní zůstávají v transcript-rejected. Zkontrolujte
stav a poslední předání k úkolu. Souběžná obnova může vyžadovat opakování
příkazu po uvolnění zámku. Nová verze nemění schéma ani nastavení hostů.

## Zálohy a přehledy od verze 1.8.2

Po instalaci načtěte nové připojení v obou aplikacích. Volné místo pro
další denní kopii ukazuje project_memory_status v daily_backup. Pole
free_bytes je volné místo na svazku s pamětí, required_bytes je dvakrát
velikost databáze plus 64 MiB a missing_bytes udává schodek. Hodnota space
je insufficient pod touto hranicí, low při rezervě menší než 1 GiB a ok při
dostatečné rezervě. Při zapnutém zálohování se upozornění přidá i do kontextu.
Pole warning upozorní také na selhání nebo chybějící či velikostí odlišnou kopii.
Po opravě lze zálohu vyzkoušet příkazem `py memory.py daily-backup`.

### Úklid dřívějších kopií

```powershell
py memory.py backup-cleanup
py memory.py backup-cleanup --apply
```

První příkaz vypíše plán. Teprve --apply zabalí rozpoznané ruční snímky v
backups do .sqlite3.gz. Jestliže existují oba denní formáty z dřívějšího dne,
starý SQLite snímek se uloží jako samostatný legacy-daily-YYYY-MM-DD.sqlite3.gz
do backups. Obsahy se mohou lišit. Původní soubor se odebere až po kontrole
rozbaleného obsahu a opakovaném porovnání původního otisku. Cíle se nepřepisují.
Vyžaduje se disk s podporou pevných odkazů a dočasné místo na jednu kopii
s rezervou 64 MiB. Aktivní žurnál, nedostatek místa nebo rozdíl při kontrole
ponechá původní soubor. Pole skipped uvádí důvod, saved_bytes skutečnou úsporu.
Při obnově použijte transfer.py s novou cestou k archivu. Bez výslovného úklidu
zůstávají ruční kopie v původním formátu. Automatické střídání denních kopií
dál uchovává sedm různých dnů.

### Předání a porady

- Stav work.status=partial znamená rozpracováno. Při vyplněném waiting_for
  se zobrazuje čekání a při decision_needed má přednost rozhodnutí.
- Prázdné volitelné údaje vynechte. Při zápisu předání se ignorují null,
  mezery a prázdné řetězce. V polích next_step, waiting_for a decision_needed
  se ignorují i samostatné hodnoty jako „Nic“, „Žádné“ a „N/A“.
- U úkolu bez Mantisu použijte work.key. Pokud přijde v task_id UUID nebo
  bez-mantis/nazev, předání ho použije jako klíč práce. Rozporné klíče se
  odmítnou. Pro běžný Mantis dál používejte číslo.
- Odpověď po uložení předání obsahuje work_check se stavem, dalším krokem,
  původem údaje a seznamem chybějících informací. Když není znám stav nebo
  další krok nedokončené práce, doplňte podklad podle skutečnosti. Pro změnu
  obsahu použijte nové request_id a původní ID v supersedes.
- Starší texty se vyhodnocují podle konkrétních výrazů. Zpráva o provedeném
  testu sama o sobě neuzavírá úkol. V položce přehledu status_source rozlišuje
  zadaný stav (provided), text poznámky (text) a deník (log). Pole missing ukáže,
  které údaje chybějí. Při poradě se rozlišují i výsledky kontrol a ostatní průběh.
- Při doplňování přepisů se uzavře doložený chybný pokus po potvrzení shodného
  předání. U odlišného request_id musí jít o jediný odpovídající aktivní záznam
  ke stejnému číslu Mantisu, ve stejném projektu a chatu do dvou minut od pokusu.
  Ověřuje se také název, obsah, doplňující pole a vazba na původní poznámku.
  Při nejasnosti zůstane hlášení k ověření. Vyřešený pokus se archivuje místně.
