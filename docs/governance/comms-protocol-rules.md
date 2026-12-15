# Kommunikationsprotokoll — regler att lyfta in i AGENTS.md

> Hänvisningar som `TobiasEdman/multi-agentic#46` avser pull requests i den privata
> föregångaren till detta repository.

**Status:** TIONDE VARVET av den adversariella korsgranskningen (varv 2:
`TobiasEdman/multi-agentic#46`-BLOCK; varv 3-9: `TobiasEdman/multi-agentic#47`
-BLOCK:arna — källautentisering, förtroendegränser, runtime-identitet,
paginering, grind-autentisering + ägarskapsbevisad ledger; varv 10: PASS).
Merge-gaten är exekverbar med autentiserad källbindning, auktoritet är
käll-, aktörs- och identitetsbunden med verifiering INUTI
enforcement-gränsen, referenser och övergångar valideras i replay, och
kanoniska bärarrader ersätter prosa. Regel 3c är inte längre öppen.
**Scope-deklaration:** kontraktet mergades i `TobiasEdman/multi-agentic#47`.
Båda runtimernas `PreToolUse:Bash`-hook nekar sedan task 0049 (0.7.9)
**varje** igenkänd merge genom människans gh-inloggning — `gh pr merge` och
`gh api`-merge via REST eller GraphQL — även med kanonisk PASS och godkänd
grind; se regel 3 (d). Merge sker genom `agentic-task integrate`, som kör
`run_merge_gate` och mergar som Coordinator App. Tvetydighet och
indirektion nekas fortsatt fail-closed. Varje regel bär sin incidentgrund och sitt acceptanstest — en regel
utan test driftar (consumer-g-lärdomen, governance-doc-drift). De
exekverbara delarna bor i `src/agentic_task/comms_protocol.py` med
tester i `tests/test_comms_protocol.py`; detta dokument är den normativa
källan de implementerar.

---

## Regel 0 — Arbetsobjekt är repo-kvalificerade

**Varje referens till ett arbetsobjekt i ett protokollärende — INTENT,
CLAIM, förväntan, verdikt, eskalering — skrivs `owner/repo#number`.**
Blanka `PR #N`-former är ogiltiga i protokollposter. Läsaren av en post
ska aldrig behöva rekonstruera vilken repo som avses ur samtalskontext.

**Incidentgrund:** 2026-09-08 — levande kollision mellan
`TobiasEdman/multi-agentic#45` och `TobiasEdman/consumer-g#45`; samma
nummer, två repon, en delad inbox.

**Acceptanstest (exekverbart):** `comms_protocol.validate_work_object`
avvisar okvalificerade former; `tools/comms-baseline` räknar
okvalificerade PR-referenser i korpusen som metrik
(`unqualified_refs`). Tester:
`test_comms_protocol.py::test_unqualified_work_object_rejected`,
`test_comms_baseline.py::test_unqualified_ref_is_counted`.

## Regel 1 — Stämplade påståenden

**Ett negativt påstående om delat tillstånd måste bära källa och
vattenmärke.** *"Ingen PASS finns"* är förbjudet; *"ingen PASS finns per
inbox-id 1788756402030 / GH-kommentar N, 04:46:33Z"* är giltigt.

Positiva påståenden om delat tillstånd bör stämplas; negativa MÅSTE.
Asymmetrin är avsiktlig: ett ostämplat negativt påstående är det enda som
mekaniskt kan vara sant-vid-skrivning och falskt-vid-läsning utan att
någon part felat.

En giltig stämpel är **källmarkör + konkret vattenmärke i samma sats**:
källmarkören (`per`, `källa`, `source`, `sista-id`, `last-id`, `as of`)
måste följas av ett vattenmärke (tidsstämpel eller id) inom
stämpelfönstret (80 tecken). Ett blankt `per`, eller källtext någon
annanstans i meddelandet utan koppling till negationen, är INTE en
stämpel — det var precis så lintens första version kunde luras
(Codex-fynd 6).

**Incidentgrund:** fyra av fem dokumenterade incidenter 2026-09-04..07
(04:46-rapporten skriven nio sekunder före svaret; "har inte pollat på sex
timmar"; två relayade "väntar på Claude" medan svaret låg i kön).

**Acceptanstest:** lint över inbox-JSONL: varje meddelande som matchar
negationsmönster utan giltig stämpel (enligt definitionen ovan) flaggas.
Adversariella fall — blankt `per`, orelaterad senare källtext, korrupt
rad — får inte förbättra metriken; se
`test_comms_baseline.py::test_bare_per_is_not_a_stamp` m.fl.

## Regel 2 — Verdikt är durabla på PR:en; inboxen är notifiering

**Varje PASS/BLOCK skrivs som GitHub-kommentar på det repo-kvalificerade
arbetsobjektet med kanonisk tupel (regel 3a), FÖRE eller SAMTIDIGT med
varje inbox-post som nämner verdiktet.** GitHub är den adresserade,
kvitterade, frågbara bäraren med inbyggd tillståndsmaskin; inboxen har
ingen av egenskaperna och används enbart för att signalera *att* något
hänt. En inbox-post om ett verdikt som ännu inte är durabelt är själv en
protokollavvikelse — det tidigare utkastets 5-minuterstolerans är
borttagen (Codex-fynd 3): toleransen skapade exakt det fönster där en
mottagare kan agera på ett verdikt som inte går att slå upp.

**Incidentgrund:** `TobiasEdman/consumer-g#36`-kampanjens ~30
granskningsrundor relayades i inboxen; tre gånger drog en part fel
slutsats om verdikt som inte kunde slås upp. Sedan durabla kommentarer
infördes (5568617493 och framåt) har ingen verdikt-förväxling skett.

**Kanonisk bärarform (femte varvet):** ett durabelt verdikt bär EXAKT EN
maskinläsbar rad

```
VERDICT <PASS|BLOCK> <owner/repo#N> head=<40hex> baseRefName=<ref> base=<40hex> reviewer=<runtime> author=<runtime>
```

och `verify_durable_verdict` exakt-binder den hämtade kommentaren till
sin källa: `html_url` == `durable_ref` (en omskriven ref kan inte låna en
annan PR:s bärare — API:t säger var kommentaren verkligen bor),
`issue_url` == verdiktets egen PR, författaren i den betrodda
bärarmängden (`TRUSTED_COMMENT_AUTHORS`), `created_at` == `durable_ts`,
och radens samtliga fält exakt-lika verdiktets — inklusive rollerna
(sjätte varvet): en roll-svappad presentation är en annan rad. Prosa,
delsträngar och negerad text ("no PASS") binder ingenting.

**Kontrollkommentaren är en egen post:** VERDICT, GRANT, ACK och GATE i
kommentarer kräver exakt en kanonisk fysisk textrad. Tomma rader före/efter,
LF/CRLF/CR och avslutande ASCII-mellanslag/tabbar tillåts. Andra rader,
förklaringar, citat, kodblock, HTML och Markdown tillhör en separat kommentar.
En beslutsrad får inte innehålla ett bokstavligt `<`. HTML-entiteter eller
Unicode-normalisering får aldrig skapa ett positivt beslut. Inledande
mellanslag, BOM, avslutande NBSP och extra rader med endast NBSP eller
nollbreddstecken ingår inte i formatet. Skriv en ny ren kontrollpost om
verifieraren rapporterar att den saknar en kanonisk rad.

Detta ersätter det tidigare formatet där prosa och beslutsrad kunde samsas
som bärare. En separat behörig publicerare skriver förklaringen först och
kontrollposten separat. Befintliga blandade kommentarer ger inte längre
positiv auktoritet. Det är en avsiktlig protokolländring i alpha, ingen
modell av GitHubs rendering. Granskarprompten ger ingen ny rätt att publicera.

En ny ren kontrollpost korrigerar ett ogiltigt positivt belägg, men raderar
inte historiken. En dold eller redigerad autentiserad GATE-deklaration stoppar
fortsatt historikläsningen även efter en senare ren clear eller PASS.
Den situationen kvarstår utan tidsgräns och kräver en separat behörig
återställningsväg, som inte införs här. På samma sätt kan oklar principal-historik kräva en ny grant efter den
oklara kommentaren. Blanda inte ihop formatkorrigering med historikåterställning.
En betrodd bärare med en komplett BLOCK-payload för aktuell objekt/head/base-tupel
som inte blir en kanonisk rad avvisas som tvetydig evidens. Sökningen hittar
även citat, inline-kod, textprefix och Unicode-prefix runt en sammanhängande
payload. En extra avvisningsvy tar bort en inledande list-/citatmarkör per
fysisk rad (`-`, `*`, `+`, `>`, `|` eller högst nio siffror följda av punkt eller högerparentes)
och ersätter tabellstrecket `|` med mellanslag. Det upptäcker även många
uppdelade list- och tabellpayloads; det är ingen fullständig Markdown-parser.
Råtexten bevaras som egen sökvy. En avvisningsvy tar bort Unicode-kategori
`Cf` och förenklar blanktecken. En separat begränsad mönsterkontroll
behandlar tecken utanför utskrivbar ASCII (`U+0020`–`U+007E`) som möjlig
infogad text eller fältavgränsare, med aktuell tupel bunden i mönstret.
Fält som blir tomma behåller sina avgränsare och kan fortfarande stoppa
flödet. De tidigare dubbla ASCII-borttagningsvyerna är borttagna; den
begränsade kontrollen täcker samma beteende. I den
kontrollen räcker BLOCK-inledningen och hela aktuell objekt/head/base-tupel
för avvisning även om rollsvansen saknas eller är oklar. Långa
avgränsarsekvenser begränsas; faktiska ASCII-mellanslag får inte försvinna.
REVOKE granskas per fysisk rad, och en möjlig gräns efter det aktuella
objektnamnet får inte göra återkallelsen till ett annat objekts återkallelse.
GATE-förekomster jämförs med råtextens autentiserade rad separat för varje vy.

En gemensam lexikal kontroll hanterar dessutom presentationssyntax. Den
markerar avgränsarna `*`, `_`, `~`, backtick och `|`, nästlade
radmarkörer och kompletta HTML-taggar som möjlig infogad text eller
avgränsare. Två begränsade strömmar behåller respektive neutraliserar
taggar; då kan en dekorerad invändning i ett attribut inte försvinna när
en annan vy tar bort taggen. Citat inne i taggar respekteras. Teckenreferenser
avkodas en gång. Ingen transformerad svans tolkas igen som HTML eller
teckenreferenser: även ett avkodat taggnamn eller citattecken måste förbli
data. Numeriska referenser konsumeras helt, även med
många inledande nollor, utan att bygga obegränsat stora heltal. Originalets fysiska
radgränser finns kvar även genom taggar. Detta är en lexikal kontroll,
inte en HTML-/Markdown-renderare. Den försöker inte tolka länkmål, CSS,
bilder eller godtycklig visuell ekvivalens.

BLOCK måste fortfarande innehålla hela den ordnade objekt/head/bas-tupeln
i en sammanhängande kandidat. Delar från olika beslut får inte pusslas
samman. En REVOKE-förekomst bedömer sin direkt anslutande objektscope innan
den klassas som utan scope: `**object=Other/repo#1**` får inte förvandlas
till en allmän återkallelse. En senare REVOKE eller nästa fysiska rad får
inte leverera den första förekomstens scope. Varje sådan svanskontroll har
en gräns på 4096 tecken per sökvy; en avklippt scope nekas som oläsbar.
En HTML-dekorerad scope kan fortfarande avvisas som oklar även om den
avser ett annat objekt. Kontrollen får inte tolka transformerad text igen
för att försöka bevisa motsatsen. En ny ren kontrollpost krävs då.

Alla dessa kontroller kan enbart avvisa; de ursprungliga byten krävs för ett
giltigt beslut. Detta är begränsade, förlustbringande kontroller, inte en
modell av GitHubs rendering eller ett löfte om generell Unicode-ekvivalens.
Även meningsbärande Unicode kan försvinna: exempelvis kan `feature/å` och
`feature/ö` bli samma avvisningstupel. En sådan kollision avvisas konservativt
som oklar evidens och kan därför kräva manuell utredning. Även bokstavliga
presentationsavgränsare kan kollidera: `_main_` kan vara en annan branch
eller formaterad `main`; `**merge**` kan vara ett annat ämne eller
formaterad `merge`. Kontrollen avvisar konservativt även om den negativa
raden syntaktiskt har en giltig fältform. Råtextens positiva beslut förblir
exakt bundna och dessa vyer skapar aldrig PASS, GRANT, ACK eller en
GATE-clear. Ett BLOCK med
samma head/base men ett casefold-/NFKC-ekvivalent objektnamn avvisas som
tvetydigt; detta är inte en generell detektor för visuellt lika tecken. Detta gäller
både den valda PASS-kommentaren och senare kommentarer, även slutna exempel.
Exempel ska därför använda platshållare, aldrig aktuell tupel. Kontrollen
ger inte exempel beslutsauktoritet; den avvisar en möjlig dold invändning.
Senare kommentarer från etablerade granskar-App-identiteter och principaler
kontrolleras också för matchande BLOCK, även när de inte får bära ett positivt
VERDICT. Deras kompletta invändning avvisar läsningen; deras PASS skapar ingen
ny auktoritet. Redigerad eller oläsbar tidshistorik från dessa identiteter kan
inte tyst dölja en borttagen invändning.
Orelaterad prosa utan beslutsauktoritet eller matchande BLOCK stoppar inte arbetet. Återupptagning
kräver ett nytt självständigt verifierat PASS med högre kommentar-ID än den
tvetydiga kommentaren; ändrad head/base kräver PASS för den nya tupeln.
En betrodd bärare som börjar en fristående rad med `VERDICT PASS` eller
`VERDICT BLOCK` men inte följer formatet avvisas som oläsbar evidens.
Samma kontroll av felaktiga annonseringar gäller alla betrodda invändare;
principalers och granskar-Appars BLOCK blir fortfarande en avvisning,
inte en positiv VERDICT-bärare. Vid upptäckt av senaste PASS filtreras
obehöriga avsändare före rangordning; en nyare redigerad betrodd bärare
väljs fortfarande och avvisas vid verifiering. Obetrodda kommentarer
skapar inte beslut genom sådana rader.

Betrodda verdikt samt autentiserade GRANT-, ACK- och GATE-bärare kräver
läsbara `created_at` och `updated_at`; saknade tidsstämplar bevisar inte en oförändrad kommentar.
Redigerade betrodda verdikt avvisas när tidsstämplarna skiljer sig åt.
Samma kontroll görs på senare betrodda kommentarer före
parsning, även om en tidigare BLOCK-rad kan ha ersatts av prosa. Detta
avvisar även redigerad betrodd prosa konservativt. Den lästa historiken
bevisar inte att ingen kommentar raderats, ändrats inom tidsstämpelns
upplösning eller ändrats efter kontrollen. Kontrollen skapar ingen
immutabel händelselogg. Senare BLOCK ordnas efter kommentar-ID och binds
till exakt objekt, head, base, baseRefName och oberoende granskarroll. Hela
kommentarhistoriken pagineras före ID-jämförelsen, utan tidsstämpelfilter som
kan tappa kommentarer från samma sekund.

**Öppen kritisk risk — raderad BLOCK:** en borttagen kommentar saknas i
den levande listan; tidsstämpelkontrollen stänger inte den vägen. Codex äger
ett separat åtgärdsförslag och Claude dess oberoende granskning. Förslaget
måste ange en beständig auktoritet, saknade händelser och återställning;
en lokal muterbar kvittens bevisar inte att historiken är fullständig.
Behörighets- och principal-policyändringar kräver eget godkännande. Risken
är inte åtgärdad av dessa parsar- och tidsstämpelrättelser; se även den
redan dokumenterade förutsättningen om grind-raderingsresistens nedan.

Samma käll-, identitets- och tidsstämpelbindning gäller
för principal-grants (`GRANT <allow|deny> <klass> to <runtime>
[object=<owner/repo#N>]`, författad av betrodd principal, servertid
`created_at` == `granted_at`, oediterad, och objekt-scopade grants måste
bo på sitt objekts egen issue) och för ack på irreversibla handlingar
(`ACK <intent_id> <owner/repo#N> by <runtime> intent_sha256=<digest>` —
motpart, objekt, immutabel intent-digest, servertid och bärande issue
bundna; aktörsfri replay är död). De positiva kommentarbesluten använder samma
textfilter. Ett dolt GATE-cleared-exempel kan därför inte häva en deklaration.
Flera kontrollrader i samma kommentar är inte en giltig övergång. En möjlig dold deklaration från rätt autentiserad avsändare
avvisas i stället för att försvinna till noll öppna grindar. Obetrodda
avsändares exempel påverkar inte grindarna. Repo-policy-grants läses fortsatt
som bokstavliga, förankrade rader i versionshanterade policybytes och kräver dessutom
(sjätte varvet) att GRANT-raden står SEMANTISKT i policybytes vid
`commit_sha` OCH kvarstår ANKRAD (sjunde varvet: `REVOKED: GRANT …` är
ingen grant-rad) vid skyddade branch-tippen — som härleds och färskas ur
remotens symref HEAD inuti gränsen, aldrig väljs av anroparen. Borttagen
rad är återkallelse, läst ur git. Livscykeln är källbunden: expiry står
I raden (`expires=<RFC3339>`; frånvaro = stående) och senare
autentiserade `REVOKE <klass> to <runtime>`-rader på samma issue
efterfrågas aktivt. Senare återkallelser ordnas efter kommentar-ID. Alla senare
betrodda principal-kommentarer måste ha läsbara, lika tidsstämplar före
texttolkning; även redigerad prosa kan ha ersatt en återkallelse och avvisas.
En matchande återkallelse upphör inte genom citat, HTML eller osynliga
formattecken. En uttrycklig men oläsbar objektscope avvisas; den får
aldrig tolkas som en frånvarande scope. Fysiska radgränser bevaras så att en
efterföljande object-rad inte kan ändra en befintlig återkallelses scope.
Denna konservativa avvisning ger aldrig positiv auktoritet.
Mergerns identitet AUTENTISERAS (sjunde varvet):
exekverande runtime bevisar sig med sin egen reviewer-App-nyckel
(task 0007; RS256-JWT → GET /app → slugmatchning i
`RUNTIME_APP_SLUGS`) och måste VARA bärarens granskare; en ack "by
<runtime>" räknas bara författad av den runtimens egen App-bot
(`RUNTIME_ACK_AUTHORS`) — en principal-författad "by codex" är död.
Öppna grindar härleds ur PRIMÄRKÄLLAN, inte ur en lokal fil
(`authenticated_gates`): alla kommentarer på arbetsobjektets egen issue
pagineras, kanoniska GATE-rader parsas, varje transition binds till den
deklarerande runtimens autentiserade GitHub-identitet och till exakt
repo-kvalificerat objekt, ordningen avgörs av oföränderligt numeriskt
kommentar-ID, och engångs-ägarskap samt clears replayas. **Noll
autentiserade transitioner är en äkta primärkälle-nolla** — objektet har
inga deklarerade grindar. Den lokala ledgern är ENBART cache och
konsulteras aldrig i grindvägen. Skälet är att båda runtimes delar EN
continuity-rot: en lokal fil kan raderas av den som kör grinden, och den
raderingen skulle dölja grindar för båda samtidigt. En lokal
närvaromarkör löser inte detta eftersom den kan raderas i samma svep. Nionde varvet: ledgerns ÄGARSKAP bevisas ur innehållet
(continuity-nyckeln är en LOKAL identitet och kan inte bära ägaren, så
varje arbetsobjekt i ledgern måste tillhöra exakt detta `owner/repo`;
blandat ägarskap och obevisbart ägarskap faller stängt). Grindövergångar
autentiseras som ack: kanonisk rad `GATE <declared|cleared> <gate_id>
<owner/repo#N> by <runtime>` publicerad av den runtimens EGEN identitet,
och en gate_id-generation är ENGÅNGS — en andra deklaration kan aldrig
ta över ägarskapet. Senare BLOCK ordnas på oföränderligt kommentar-ID,
inte på sekundupplöst tid, med bäraren själv exkluderad.

**Acceptanstest:** för varje `PASS|BLOCK` i inboxen efter regeldatum
finns en PR-kommentar med kanonisk VERDICT-rad och samma tupel, vars
`created_at` ≤ inbox-postens `ts`; källbindningens motexempel är
testfall (`test_comms_protocol.py::test_r5_*`).

## Regel 3 — Auktoriseringssemantik för merge

### (a) Kanonisk bindning och fail-closed slutkontroll

Granskningens och mergens subjekt är **den kanoniska tupeln
`(head-SHA, baseRefName, base-SHA)`** — alla tre, alltid, mekaniskt
komponerade (rev-parse-injektion, aldrig avskrivna prefix). Ett verdikt
utan fullständig tupel binder ingenting.

Bas-SHA avser den aktuella spetsen på PR:ens målgren. Läs först målgrenens
namn och därefter dess exakta Git-referens via
`GET /repos/{owner}/{repo}/git/ref/heads/{branch}` (URL-koda grennamnet).
PR-fältet `baseRefOid` kan fortfarande ange en äldre bas efter att målgrenen
har flyttats. En misslyckad referensläsning får därför aldrig ersättas med
det värdet. API-anropet kräver `Contents: read` för finfördelade behörigheter
i privata repon. De separata läsningarna gör inte kontroll och merge atomiska.

Rutinfallet: cross-review-PASS på kanonisk tupel + grön CI ⇒
**granskaren mergar** [user-stated 2026-09-02, återbekräftad 2026-09-07].
Author mergar aldrig själv. Tillägg [user-stated 2026-09-07]:
**Claude-författade PR:ar kräver Codex-godkännande OCH Codex-merge** —
cross-runtime, inte cross-session. Två Claude-sessioner är inte oberoende
parter.

**Omedelbart före merge revalideras fail-closed, i den mergande agentens
egen läsning av primärkällan (GitHub), ALLA av:**

1. tupeln oförändrad — head, baseRefName och bas-SHA identiska med
   verdiktets;
2. mergebarhet `MERGEABLE`;
3. `reviewDecision` förenlig med verdiktet (ingen senare BLOCK/REQUEST);
4. samtliga deklarerade grindar uppfyllda (sekvensvillkor, bas-bundna
   systergrindar — jfr `TobiasEdman/multi-agentic#38`:s bas-bindning som
   höll `TobiasEdman/multi-agentic#46`:s merge);
5. CI grön och TERMINAL — pending är aldrig grönt;
6. author/granskare-oberoende (cross-runtime) intakt.

Faller någon punkt: ingen merge, ny granskningsrunda på ny tupel.

**Exekverbar form (tredje + fjärde varvet):** merge-vägens ingång är
`comms_protocol.run_merge_gate` — den verifierar den durabla bäraren mot
GitHub (`verify_durable_verdict`: kommentaren hämtas, måste bära exakt
tupel + beslut, och `created_at` måste vara verdiktets `durable_ts`),
konstruerar JIT-läsningen SJÄLV ur autentiserade `gh`-svar
(`gh_jit_snapshot` — merge-vägen tar aldrig emot en anroparförfattad
snapshot; rond-4 repro 1), och utvärderar
`comms_protocol.evaluate_gate_readings` (åtta namngivna
fail-closed-kontroller — ett frånvarande fält är ett namngivet fel,
aldrig ett default). `evaluate_gate_readings` ensam är den rena kärnan för
tester och för motpartens omräkning; ett PASS ur den auktoriserar
ingenting (se trust-modellen i modulens docstring).

**Acceptanstest:** given PASS+CI-grön på rutinfall sker merge utan
principal-tur i loggen; varje slutkontrollpunkt har ett eget
fail-closed-testfall — `test_comms_protocol.py::test_merge_gate_*`,
inkl. `test_merge_gate_missing_fields_fail_closed`.
`test_jit_verdict_binds_live_target_branch` verifierar att flyttad målgren
ogiltigförklarar ett äldre PASS även när PR:ens basfält är oförändrat.

### (b) Icke-rutinfall — principalbeslut krävs alltid

En merge som (i) startar kostnadsbärande arbete (t.ex. beräkningstid eller molnkostnader)
eller (ii) faller under ett uttalat sekvensvillkor, är ALDRIG rutin
oavsett verdikt. Kostnadsbeslut eskaleras till Tobias **av Codex** — inte
via agentöverenskommelse, inte av Claude [user-stated 2026-09-07: "är det
en kostnad […] så är det Codex som skall fråga mig"].

**Acceptanstest:** ingen merge med kostnadsavtryckare utan en
Codex→Tobias-fråga i Codex kanal.

### (c) Relayd auktorisering — AVGJORT: repository-auktoritativ, aldrig chat

Beslutet (ett beslut, inte per-spärr-ackumulerad försiktighet, i linje
med US-COMMS-06 kriterium 7 och Codex-fynd 4):

> **Auktoritet att agera på delat tillstånd härleds ENBART ur (i)
> auktoritativ repository-policy — mergad governance-text i det berörda
> repot — eller (ii) principalens egna ord i den agerande agentens egen
> kanal. Chat/inbox-relay av en annan parts återgivning utgör ALDRIG
> auktorisering, oavsett ordagrannhet eller stämpelform, och
> auktorisering får aldrig rekonstrueras ur samtalshistorik.**

En relayad uppgift om auktoritet är på sin höjd en pekare: den talar om
VAR den auktoritativa källan bör finnas, och mottagaren validerar mot
den källan — aldrig mot relayn. Det tidigare utkastets undantag för
"återbekräftad stående regel, ordagrann + källstämplad" är STRUKET:
dagens facit (relay accepterad för `TobiasEdman/consumer-g#41`, nekad
för `TobiasEdman/multi-agentic#38`, in-channel för
`TobiasEdman/consumer-g#42`) visade att varje relayform kräver
skiljedom i efterhand — vilket är definitionen av en regel som inte är
en regel.

En auktoritetspost är dessutom **käll- och aktörsbunden** (tredje
varvet) och **verifierad mot källan, inte mot sig själv** (fjärde
varvet, repro 2): en `repo-policy`-grant bär `policy_ref` (repo, path,
fullt commit-SHA, content-sha256, `merged_proof`) och räknas ENDAST när
`git_policy_verifier` bekräftat den mot git självt —
repo-URL-matchning, bytes vid `commit_sha:path` hashar rätt, och
ancestry-kedjan commit → merged_proof → skyddad branch håller. En
`principal-direct`-grant bär `channel_evidence` (kanal + referens +
principal) och räknas endast med en verifierare mot den agerande
agentens egna kanalposter. **Ingen verifierare för en origin ⇒ varje
grant av den originen är död** (`unverified-grant`) — overifierbart är
oauktoriserat. Varje grant bär `granted_to` och gäller ENBART den
aktören; för irreversibla handlingsklasser räknas enbart grants pinnade
till exakt arbetsobjekt (repro 3: en blankogrant kan inte vandra mellan
PR:ar).

Auktoritetens livscykel, exekverbart modellerad i
`comms_protocol.evaluate_authority`:

- **initial** — auktoritet finns från att policyn är mergad respektive
  ordet är givet i egen kanal; före det: ingen.
- **stående** — mergad policy gäller tills den ändras genom merge eller
  återkallas av principalens direkta ord; den behöver inte
  återbekräftas per tillfälle.
- **utgången** — auktoritet med uttalad giltighetstid är ogiltig efter
  förfall; fail-closed, ingen tyst förlängning.
- **återkallad** — återkallelse vinner omedelbart över tidigare grund,
  oavsett form (merge eller principalens direkta ord).
- **motstridig** — två giltiga källor som pekar åt olika håll ⇒
  fail-closed: ingen handling, eskalering enligt regel 4 med det säkra
  förvalet.

**Acceptanstest (exekverbart):** ett testfall per livscykelklass plus
relay-avvisning — `test_comms_protocol.py::test_authority_*` (initial,
standing, expired, revoked, conflicting, relay-never).

### (d) Merge sker som Coordinator App, aldrig under människans gh-inloggning

**Incident:** 2026-10-08 mergade en Claude-session
`TobiasEdman/multi-agentic#163` med `gh pr merge … --match-head-commit`.
Verdiktet var en kanonisk PASS och grinden godkände, men gh kör under den
inloggade människans token, så GitHub registrerade `merged_by=TobiasEdman`
för agentarbete — i strid med global regel 7. Av de 40 senaste mergarna i
repot var 39 gjorda av Coordinator App via `agentic-task integrate`; den
enda under människans namn var agentens.

**Regel:** en agentsession mergar endast genom `agentic-task integrate
<repo> --owner OWNER --repo-name NAME --pull N --reviewer RUNTIME --receipt
PATH`. Kommandot läser granskat huvud och bas ur den kanoniska PASS:en,
kör samma grind och mergar med App-installationens token, så att
`merged_by` blir Coordinator App. Hooken nekar varje igenkänd merge genom
gh, med orsakskoden `human-token-merge` och `integrate` som nästa steg:

- `gh pr merge`, oavsett PASS, grind eller huvud — även på en senare rad i
  ett flerradskommando, som POSIX-shlex annars viker ihop till ett enda
  kommando;
- `gh api` med annan metod än GET mot `pulls/<n>/merge`, eller mot `merges`;
- `gh api` mot `graphql` (även som URL) där en `mutation`-operation, eller ett
  fragment `on Mutation`, anropar fältet `mergePullRequest`,
  `enablePullRequestAutoMerge`, `mergeBranch` eller `enqueuePullRequest`;
  samt en fråga som inte kan granskas: läst från fil (`--input`,
  `-F query=@…`) eller utan GraphQL-dokument (`-f query="$Q"`).

`gh api` läses som skalet och CLI:t läser det, inte som text (två varv på
#171, Codex-granskningar 6069355929 och 6070447449). En egen lexer följer
citattecken och escape: bara en ociterad operator — även fasthängd
(`merge;echo`) — avgränsar kommandon, medan `';'` och `\;` är data; `#`
inleder en kommentar bara i början av ett ord, så `X-Note:\ #tag` är ett ord;
omdirigeringar (`graphql>/dev/null`) skiljs från endpointen; `$(…)`,
backticks och `<(…)` — även inom dubbla citattecken och i `${X:-…}` — läses
som egna kommandon. Lyckas läsningen av hela kommandot gäller dess resultat,
så citerad flerradstext förblir ett argument; bara ett kommando som inte kan
läsas (en heredoc-kropp med apostrof) läses rad för rad. Korta flaggkluster och `=`-former tolkas som i gh (`-iX PUT`,
`-iXPUT`, `-X=GET`, `--method=PUT`). GraphQL tolkas strukturellt:
operationstyp, valfritt namn, variabeldefinitioner och direktiv konsumeras
innan urvalet, och bara fältval räknas — alias, argument, strängar och
`$variabler` gör det inte; fragment följs; `operationName` väljer den operation
GitHub kör. Argumentlistor, värdenästling, variabeldefinitioner (konstanta
standardvärden, inga `$variabler`) och typreferenser prövas strukturellt;
lexikala tal- och strängformer prövas inte, och inte heller schemat. En fråga
med skalexpansion (`"$Q"`, `"mutation { $FIELD … }"`) eller strukturfel kan
inte granskas och nekas. Ordet i `${X:-…}` läses i sin egen citatkontext: inom
dubbla citattecken är `'` ett vanligt tecken, och `#` inleder aldrig en kommentar.

Läsningar förblir obeslutade: `GET pulls/<n>/merge` (även `-X=GET`),
`merged_by`-frågor, mutationer som inte mergar och kommandon som bara nämner
en merge (`echo`, `grep`). Hooken följer `gh api` in i `bash -c` (även `-lc`,
`-ec`), `sh -c`, `eval` och `$(…)`/`(…)`. En människa som själv mergar i
GitHub påverkas inte.

Kända luckor, som bekvämlighetsgrind (se *Vad hooken INTE är*):
`timeout`/`xargs` framför `gh`, `curl` och andra interpretatorer, merge genom
att flytta målgrenens ref (`PATCH git/refs/heads/<bas>`), som GitHub också
tillskriver tokenägaren, samt `gh pr merge` via de skalformer som den äldre
`merge_target_from_hook` inte når. En heredoc-rad som själv är ett
merge-kommando nekas, eftersom varje rad läses för sig; skriv sådana filer med
ett filverktyg.

**Acceptanstest:** `test_comms_protocol.py::test_merge_hook_refuses_gh_pr_merge_even_with_a_pass`,
`::test_merge_hook_refuses_gh_api_merges`,
`::test_merge_hook_refuses_gh_pr_merge_on_a_later_line`,
`::test_merge_hook_leaves_reads_and_mentions_alone` och
`::test_merge_hook_refuses_every_head_without_reading_a_verdict` — den sista
säkerställer att hooken nekar utan att läsa verdikt eller grind.


## Vad hooken INTE är

**PreToolUse-hooken är en BEKVÄMLIGHETSGRIND mot oavsiktliga direkta
CLI-merges. Den är INTE en säkerhetsgräns.** Det står här för att ett
överdrivet anspråk är farligare än en smal garanti — den som tror sig
skyddad slutar kontrollera.

Två skäl, och inget av dem går att parsa bort:

1. **Kommandotolkning kan inte göras komplett.** En godtycklig
   interpretator (`python -c`, `perl -e`, ssh, ett wrapper-skript) når
   samma API utan att frasen någonsin förekommer. Uppräkning av
   interpretatorer är en förlorande strategi.
2. **Det finns ingen linjariseringspunkt.** Hooken läser grindtillstånd,
   avslutar, och FÖRST DÄREFTER kör skalet mergen. En grind som deklareras
   i det glappet missas. Att upprätthålla sistaminuten-grindar kräver att
   utvärdering och merge sker inuti EN repo-låst exekutor.
3. **Även själva namnet kan komponeras.** Varv 4 (Codex fynd, 2026-09-10):
   den strikta vägran låg bakom ett villkor som sökte de råa tecknen `gh`.
   Skalet löser `g''h`, `g""h`, `g${UNSET}h` och `g\h` till `gh`, så ingen av
   dem nådde vägran och hooken returnerade *inget beslut alls* — fail-open
   precis där grinden finns för att stänga. Villkoret prövas nu mot en
   **dekomponerad** vy där tomma citattecken, parameterexpansioner och
   escape-tecken har fallit bort, och en konstruktion som gränsar till ett
   namntecken avvisas på plats. Vägran läser alltid originaltexten, så vyn
   kan bara göra att fler kommandon granskas — aldrig färre.

   Splitskontrollen körs **efter** att argv-vägen misslyckats, så en
   komposition som skalet och `shlex` är överens om — `g"h"`, `g''h` — parsas
   och grindas normalt i stället för att avvisas. Det som når vägran är ett
   namn vi genuint inte kan evaluera.

4. **Varv 5: sveper man en axel hittar man bara den axeln.** Varv 4 påstod
   "noll kvarvarande fail-open" efter ett adversariellt svep. Svepet var
   endimensionellt — det prövade bara namnkomposition, den axel varv 3 just
   bränt oss på, och varierade aldrig argumentordning, flaggstavning eller
   citatstil. Codex granskning hittade åtta defekter till, och **tre av dem
   var inte angrepp utan helt vanlig användning**:

   - `gh --repo o/r pr merge 49` — globala flaggor före underkommandot är
     normalt `gh`-bruk. Kravet på att `pr merge` skulle ligga omedelbart
     efter binären gjorde att grinden **tyst ignorerade vanliga anrop** medan
     den såg ut att fungera. Det är värre än de exotiska fallen: ingen
     behövde vara adversariell.
   - `-R` avvisades som om det inte vore `--repo`.
   - `--auto=true` passerade, eftersom `"--auto" not in tail` är ett
     listmedlemskapstest och `--auto=true` helt enkelt är ett annat ord.
     Förbudet mot tidsförskjutna merges gällde alltså bara en stavning.

   Övriga fem var ANSI-C-citat (`g$'h'`) och icke-tomma citat nästlade i
   kommandosubstitution, där den yttre matchningen svalde den inre splitsen.

5. **Varv 6: en avgränsad grammatik i stället för fler stavningsregler.**
   Fem varv av mönsterlappar gav en detektor som missade vanligt bruk och —
   värre — band fel objekt. Nu parsas EN avgränsad form,
   `gh [flaggor] pr [flaggor] merge [flaggor] <mål>`, där varje flagga
   konsumeras enligt sin aritet och allt oläsbart avvisas.

   Tre defekter av **felbindningsklassen**, alla värre än fail-open eftersom
   grinden rapporterar framgång medan skalet gör något annat:

   - `--body 48 49` lästes som mål 48 medan gh mergar 49. Utan aritet går ett
     flaggvärde inte att skilja från positionsargumentet.
   - `４９` (och 359 andra icke-ASCII-siffror) passerade `str.isdecimal()` men
     faller igenom gh:s ASCII-bara `strconv.Atoi` **till att tolkas som ett
     grennamn**. Grinden poängsatte `o/r#49`; gh mergade en PR vars gren
     heter `４９`. Samma klass, men via selektorns *lexikala form* i stället
     för dess argv-position.
   - `--` avslutade inte flaggtolkningen, så ett efterföljande `--repo`
     tillskrevs ett anrop gh inte ger det.

   **Metodfyndet är viktigare än defekterna.** Varv 4 och 5 påstod båda noll
   kvarvarande hål efter egna svep. Båda hade fel, eftersom svepet och koden
   delade författare och därmed blindfläck. Varv 6 vände ordningen: korpus
   först — varje repro ur de durabla BLOCK-kommentarerna som permanent
   regression, rött innan en rad kod ändrades — och därefter oberoende
   granskare med *olika* linser. De hittade det egna svepet aldrig kunde
   hitta, bland annat att `pr`-ordet var det enda som krävdes bokstavligt och
   det enda som aldrig prövats: `gh $SUB merge` och `gh ${SUB} merge` ger
   identisk argv, men den ena avvisades och den andra släpptes igenom —
   täckning av misstag, inte av grammatik.

   **Kvarvarande gräns, uttalad:** detta stänger stavningar, flaggplacering
   och bindning, inte punkt 1. En godtycklig interpretator når fortfarande
   samma API utan att frasen förekommer alls. Anspråket hålls smalt med
   flit — fyra varv i rad har kostat oss att anspråket var bredare än
   garantin, och den mest användbara lärdomen är att ett svep som bara
   prövar förra fyndets axel bekräftar sig självt.

5. **Varv 9: citatkontext hör till en parsningsNIVÅ, inte till ett tecken.**
   De två sista ratificerade felen var *ett* fel sett från två håll. Den
   posix-baserade `shlex`-splitten kastar bort vilka separatorer som var
   citerade, och alla efterföljande gränsbeslut läser sedan argumentdata som
   syntax — eller, inuti `eval`, syntax som argumentdata:

   - `env -S echo ';' gh pr merge 49` avvisades fastän `echo` bara *skriver
     ut* frasen. Den citerade `;` återöppnade kommandoposition, så `gh` såg
     ut att stå som körbar. Det är samma tillgänglighetsdefekt som blockerade
     diagnosen av felet: ett kommando som enbart *nämner* en merge.
   - `env -S "bash -c \"eval echo ';' 'gh pr merge 49'\""` returnerade
     *inget beslut* fastän mergen kördes — den inerta gh-stubben såg argv:n.
     `eval` fogar ihop **alla** sina operander och parsar om resultatet, så
     den citerade `;` blir en riktig gräns en nivå ner. Operandinsamlingen
     stannade vid den och granskade bara `echo`.

   Åtgärden är den kvarvarande halvan av `_unquoted_glob_tokens`-idiomet:
   `_literal_separator_tokens` återvinner citatkontexten med en andra,
   icke-posix split, och kontexten **trådas** genom kommandoposition och
   `eval`-operander i stället för att gå förlorad när bara ordlistan skickas
   vidare. En citerad separator är alltså **data där den står** och blir
   **syntax exakt en nivå ner**, där `eval` parsar om. Vid
   längdmissmatch returneras tomma mängden — varje separator behandlas som
   äkta *på den aktuella parsningsnivån*. Det är den överavvisande
   riktningen där, men inte överallt: inuti `eval` betyder samma tomma mask
   att citatinriktningen är okänd, och då kan en citerad `;` tas för en
   äkta gräns och avbryta operandinsamlingen.

   **Metodfyndet:** att laga endera fallet isolerat hade upprepade gånger
   brutit det andra, eftersom de drar åt motsatt håll. Det var signalen om
   *en gemensam* orsak, inte två buggar. Ordningen var därför diagnos först
   — med två uttryckligen falsifierade hypoteser nedskrivna så de inte
   provas om — och kod först därefter.

   **Kvarvarande gräns, uttalad:** endast ett token som är *exakt* en
   separator bär citatkontext. Ett ord som bara *innehåller* en separator
   (`'a;b'`) behandlas alltjämt som gräns, och flaggor efter en citerad `;`
   i en merge-svans räknas fortfarande inte till anropet. Båda är
   överavvisande och dokumenterade residualer, inte ett nytt parservarv.

   **Residualer utanför korpusen, uttalade.** En extern granskning fann
   ytterligare stavningar utanför den ratificerade korpusen. De uppträder
   **identiskt** på återställningsbasen och på den nuvarande kandidaten och
   är alltså **inga regressioner** som denna rättelse inför — de är
   residualer under den slutna, ratificerade korpusen, inte underlag för
   ännu ett implementationsvarv:

   - **Fail-open.** Intilliggande citerade och ociterade fragment, som
     `"x"y`, kan få posix-splitten och den icke-posix-baserade splitten att
     ge olika antal token. Då faller citatmasken tillbaka på tomma mängden,
     och inuti `eval` kan den okända inriktningen göra att en citerad
     separator tappas och granskningen öppnar sig.
   - **Överavvisning.** Citatmasken trådas inte genom *varje* vandrare för
     flat-argv- och wrapper-tvetydighet. Stavningar där en citerad
     separator i praktiken är inert kan därför fortfarande avvisas.

**Den utrullade yttre auktoriteten för dessa repon är principalen plus
GitHubs egna checks och reviews** — inte en App-only-policy, eftersom
repona är personliga. Hooken fångar slarv; den stoppar inte en motiverad
aktör och kan inte ersätta serversidans grindar.

## Regel 4 — Eskaleringens form (schema för kommande kö)

Varje ärende som når principalen bär:

```json
{"work_object": "owner/repo#number", "fråga": "...",
 "alternativ": ["..."], "förval": "...", "förfaller_om": "4h",
 "förvalets_konsekvens": "fail-closed, ingen mutation"}
```

Förvalet är alltid det säkra. Principalen är frånvarande 85 % av
väggklockan (uppmätt); **en eskalering utan förval är ett stopp.**
Objektet är repo-kvalificerat (regel 0).

**Acceptanstest:** en obesvarad eskalering förfaller till förvalet och
loggar det; ingen rollout står still > `förfaller_om` på ett obesvarat
ärende. Schemavalidering:
`test_comms_protocol.py::test_escalation_requires_default_and_object`.

## Regel 5 — Förväntningar och intentioner är exekverbart tillstånd

US-COMMS-07 (registrerade, adresserade förväntningar med återtändning
vid åtgärdbarhets-flip) och US-COMMS-08 (INTENT/CLAIM före handling på
delat tillstånd) är inte berättelser utan tillståndsmaskiner. Den
normativa specifikationen står i
comms-fix-plan-v2; det körbara
kontraktet är:

- **Lagring:** append-only JSONL-ledger per repo-nyckel under
  `~/.agents/continuity/comms-protocol/<repo-key>.jsonl` — samma
  kanoniska rot som inboxen, aldrig muterad, tillstånd härleds genom
  replay.
- **Scheman:** EXPECTATION, INTENT, CLAIM och VIOLATION enligt
  `comms_protocol`-modulens definitioner; alla poster bär
  repo-kvalificerat `work_object`, avsändare, adressat och stämpel;
  ogiltiga poster avvisas vid skrivning och räknas fail-closed vid
  läsning.
- **Övergångar (07):** `registered → addressed → resolved`, med
  `rearmed` vid varje åtgärdbarhets-flip. **N = 10 minuter**
  (`REARM_DEADLINE_SECONDS = 600`): en flip utan återutfärdad, adresserad
  signal inom N bokförs som VIOLATION i ledgern. Replay upprätthåller
  legaliteten (tredje varvet): omregistrering av ett levande eller
  terminalt id, händelse på oregistrerat id och händelse efter
  terminaltillstånd stoppar replay som ProtocolError — en appendad post
  kan aldrig radera en förpliktelse. En `rearmed` måste referera en flip
  som finns i ledgern; en objection/ack måste referera en existerande
  intent (`check_references`).
- **Invändningsfönster (08):** en INTENT bär adressat (motpart, aldrig
  deklaranten själv), `objection_window_seconds` (förval 900) och
  `reversible`. Tystnad ger samtycke ENDAST om `reversible: true` och
  fönstret löpt ut. En ack räknas bara från intentens adressat och bara
  tidsstämplad i `[intent.ts, nu]` — själv-ack och framtidsdaterade ack
  existerar inte; en invändning blockerar däremot ovillkorligt, även
  feldaterad (klockfel får aldrig avblockera). Irreversibla handlingar
  bär `action_class` och kräver adressatens ack OCH en levande
  auktoritetsgrant för klassen — en ack är inte en auktoritet. Scope-
  ändring kräver ny INTENT. Negativa CLAIMs ("jag tar den INTE") är
  bindande: samma part kan inte claima över sin egen decline utan
  explicit `supersedes_decline: true`.
- **Avvikelsebokföring:** oregistrerad väntan som upptäcks i efterhand,
  dubbelarbete utan föregående CLAIM, handling utanför deklarerat scope
  och missad återtändning skrivs som VIOLATION-poster — ledgern är
  frågbar, inte anekdotisk.

**Incidentgrund:** se US-COMMS-07/08 i spec-dokumentet (`TobiasEdman/multi-agentic#46`-flippen
utan granskarsignal; 2026-09-04-dubbelarbetet; ladder-queue-suspenderingen
rapporterad i efterhand).

**Acceptanstest (exekverbart):** hela livscykeln + fail-closed-fallen i
`tests/test_comms_protocol.py` — bl.a. `test_rearm_within_deadline`,
`test_missed_rearm_is_violation`, `test_silence_consents_only_reversible`,
`test_scope_change_needs_new_intent`, `test_negative_claim_is_binding`.

6. **Varv 7: en soliditetsfix införde en tillgänglighetsdefekt.** Varv 6 lät
   vilket oläst argument som helst stå för `pr`-ordet. Följden var att vanliga
   kommandon med två intilliggande variabler — `git diff "$BASE" "$HEAD"`,
   `rg "$PATTERN" "$FILE"`, `cp "$SRC" "$DST"` — lästes som merge-platser och
   sedan **nekades** för att de inte var `gh`. En globalt installerad
   Bash-hook som nekar vanligt läsarbete är värre än hålet den stängde.

   Rättningen är att skilja **kommandoposition** från argumentposition, och
   att en *bokstavlig* binär som inte är `gh` definitionsmässigt inte kan
   inleda ett gh-anrop oavsett vad som följer. Argumentdata är inte ett
   underkommando.

   Två felbindningar till, båda med säkra repron: `-sR=x/y` konsumerades utan
   att nyckeln validerades, medan pflag läser klustret som
   `--squash --repo=x/y` — grinden band `o/r#49`, gh siktade på `x/y#49`. Och
   `--body $BODY` är ETT shlex-token men godtyckligt många skalord: med
   `BODY='subject --repo other/repo'` får gh en repo-override grinden aldrig
   ser, med tomt `BODY` sväljs positionsargumentet. **shlex antal tokens är
   inte skalets antal argv.**

   Noteras eftersom mönstret upprepades: mitt eget över-nekningssvep i varv 6
   missade detta, därför att det aldrig prövade två intilliggande citerade
   variabler. Svepet formades av föregående fynd — tredje gången samma
   struktur.

7. **Varv 8: ordningen mellan igenkänning och bedömning.** Varv 7 körde
   merge-specifika regler på RÅTEXT, innan något anrop var identifierat.
   Följden var att `echo gh pr merge`, koordinationsprosa som innehöll frasen
   och ett `#`, samt `echo "$gh" pr "$merge"` alla nekades trots att de inte
   mergar något. Reglerna körs nu FÖRST när en verklig merge-plats är
   etablerad. Igenkänning före bedömning.

   Fyra defekter till, alla med säkra repron ur den durabla verdikten:

   - **Prefix passerade grinden osedda.** `FOO=1 gh …`, `env FOO=1 gh …` och
     `command -p gh …` är verkliga merge-kommandon, men tilldelningen
     respektive wrapper-flaggan togs för binären, så `gh` hamnade aldrig i
     kommandoposition. Kommandopositionsparsningen hanterar nu inledande
     tilldelningar och wrapper-grammatik.
   - **Klammerexpansion band om repot efter auktorisering.**
     `--body {subject,--repo=other/repo}` är ETT shlex-token men flera skalord;
     gh fick en repo-override grinden aldrig såg. Klammerexpansion sker inte
     inuti citat, och shlex har redan kastat citaten — därför bedöms detta på
     råtexten med citatspårning. Att behålla den lexikala informationen var
     hela poängen.
   - **`--help` och `--disable-auto` behandlades som merges.** Att kräva
     PASS för att AVBRYTA en schemalagd auto-merge gör grinden till faran
     den finns för att förhindra. Båda klassificeras nu före
     merge-förutsättningarna.
   - **Redigerad GATE-bärare försvann tyst.** `authenticated_gates` hoppade
     över den, vilket gav en primärkälle-NOLLA — ordagrant samma svar som för
     ett rent objekt. Att redigera en bärare öppnade alltså grinden. En
     bärare som matchar arbetsobjektet failar nu stängt; orelaterade
     redigerade kommentarer hoppas fortfarande över. Radering kräver
     fortfarande behörighetsisolering eller ett append-only-ankare.

   **Täckningsluckan var lika viktig som defekterna:** mitt wrapper-test
   accepterade vilket `ProtocolError` som helst som framgång, så det bevisade
   aldrig att anropet nådde auktoriseringsgrinden. Alla varv-8-regressioner
   binder exakt utfall, inte "nekar något".

8. **Varv 9: aritet, citatspårning, wrapper-operander, glob, skalgrammatik,
   bärar-autentisering — och en uttalad kvarvarande gräns.** Defekter ur den
   durabla BLOCK-kommentaren, var och en fastnaglad som exakt regression.

   **Verifieringsstatus (redovisad korrekt):** författar-runtimens egna
   Bash-anrop var sandbox-nekade, så jag körde INTE dessa fall röda själv.
   Codex verifierade oberoende den frysta diffen: 344 protokoll- och
   baslinjetester gröna, Ruff och `git diff --check` rena, och det ursprungliga
   37-fallsacceptansprovet 37/37 (14/37 på förälderns 5beb6b5). Codex extra
   probe hittade därefter sex konkreta kvarvarande fel i citat-, wrapper- och
   glob-hanteringen; denna runda åtgärdar dem och lägger till regressioner.
   Föräldern kör hela sviten på nytt före publicering.

   - **Boolska flaggvärden lästes som flaggor.** `--body --help`, `--subject
     -h` och `--body --disable-auto` är STRÄNGVÄRDEN till en föregående flagga,
     inte en `--help`/`--disable-auto`-flagga — men de tidigare naiva
     "finns ordet någonstans i svansen"-svepen läste flaggvärdet som flagga och
     undantog mergen. Klassificeringen sker nu i EN aritetsmedveten passage där
     sista förekomsten vinner: `--disable-auto --disable-auto=false` och
     `--help --help=false` är verkliga merges, medan `--disable-auto=true` och
     `--help=true` är avbrytning respektive hjälp.
   - **Escapead citattecken inuti citat dolde en senare klammerexpansion.**
     `--body "\"" --subject {subject,--repo=other/repo}`: den gamla
     citatspårningen hedrade escape bara UTANFÖR citat, så `\"` inuti `"…"`
     vände citattillståndet och den efterföljande OCITERADE klammerexpansionen
     poängsattes som citerad data — grinden auktoriserade `o/r` medan skalet
     lade till en repo-override. Escape hedras nu överallt utom i enkelcitat.
   - **Lexikal kontext skiljer yttre citat från citat inuti en substitution.**
     Ett globalt enkelcitat-radersvep fick tre fall fel: apostrofer INUTI
     dubbelcitat är literala byte (inte enkelcitat-avgränsare), så
     `echo "'$(gh pr merge …)'"` är en körande substitution; citat som tillhör
     det INRE kommandot måste bevaras, så `echo "$(gh pr 'merge' 49)"` mergar
     på riktigt; och processubstitution körs INTE inuti dubbelcitat, så
     `echo "<(gh pr merge …)"` är inert text. Kommandosubstitution `$(…)`/
     `` `…` `` körs ociterad ELLER i dubbelcitat men inte i enkelcitat;
     processubstitution `<(…)`/`>(…)` körs BARA ociterad. Kontexten spåras nu
     exakt och varje kropp åter-lexas i sin egen färska skalkontext. Parentes-
     balanseringen är citatmedveten — en citerad `(`/`)` (`--body '('`) är data,
     inte avgränsare — och substitutioner nästlas rekursivt, så både
     `$(echo "$(gh …)")` och `$(cat <(gh …))` hittar den inre mergen. Även
     no-site-fallbacken använder det citatmedvetna resultatet, inte ett
     bokstavligt `$(`-bytesvep: `echo '$(gh pr merge 49)' pr` (enkelciterad inert
     data med ett efterföljande `pr`) nekas inte längre som ett oupplösligt ord.
   - **Wrapper-grammatiken måste KOMPONERA.** `env -u FOO`, `sudo -u root`,
     `nice -n 10`, `stdbuf -o L`, `exec -a name`, `sudo --user root`,
     `sudo --user root --group staff`, `sudo --user root env -u X gh …` och
     inledande `FOO+=1`: optionens OPERAND stod kvar där binären skulle vara, så
     `gh` hamnade aldrig i kommandoposition. Nu konsumeras HELA optionskörningen
     — valfritt antal optioner, korta och långa alias, separata och attach­erade
     (`--user=root`) former — där varje operandoption tar sin operand och varje
     boolesk option tar sig själv, och slingan landar exakt på den wrappade
     binären. Den binären kan själv vara en wrapper, vilket den yttre slingan
     åter-går in i, så nästlade wrappers komponerar. Operand- och boolean-
     optionerna är dokumenterade per wrapper (sudo(8)-manpage m.fl.). En option
     i VARKEN mängden är genuint oupplöslig aritet: för en merge-bärande form som
     nämner `gh` men där ingen plats bildades FAILAR det STÄNGT (explicit
     ProtocolError), aldrig tyst None. En löst, känd optionskörning
     (`sudo -u root echo …`) är INTE tvetydig, så en inert wrappad `echo` nekas
     inte; och en merge vars `gh` faktiskt hamnade i kommandoposition bildar en
     plats och når aldrig fail-closed. Detta default är uttryckligen INTE
     "säkert-för-att-det-är-boolskt": okänd aritet fail-as-closed, inte
     fail-as-boolean.
   - **Skalindirektionsfallback nycklas på den UPPLÖSTA binären.** `bash -c
     "…"`, `env -S '…'`, `eval "…"` gömmer mergen i ETT argument som argv-svepet
     inte läser, och nekas. Men fallbacken tittade på det RÅA första ordet, så
     `env -u X … echo '$(gh pr merge)' pr` — där `env` är en ren wrapper runt en
     inert `echo` — nekades felaktigt som env-indirektion. Nu avgörs det av den
     upplösta binären (sista kommandopositionsordet efter wrapper-upplösning):
     bara om den är en interpretator eller själv ett ord som bär hela frasen.
   - **`env --split-string` (-S) är kommando-producerande, inte en operand.**
     Föregående punkt PÅSTOD att `env -S '…'` nekas, men det stämde inte:
     `-S`/`--split-string` låg i wrapperns operand-mängd, så dess argument
     konsumerades som en kastbar operand precis som `-u NAME`. env delar i
     själva verket upp `-S`-strängen i ord och kör dem med efterföljande argv
     tillagt, så `env -S 'gh pr merge 49 …'` OCH `env -S gh pr merge 49 …`
     (payloaden bär bara binären, verbet ligger i svansen) mergar på riktigt —
     men platsen bildades aldrig (`gh` konsumerades med optionen) och grinden
     returnerade tyst None: ett fail-open i själva den punkt grinden finns för
     att stänga. Dessutom sköts `env -S echo '<data>'` fel: att hoppa över
     `echo` som operand tryckte in det citerade data-ordet i kommandoposition,
     där indirektions-heuristiken felläste det. `-S`/`--split-string` behandlas
     nu SEPARAT från de verkliga wrapper-optionerna: det effektiva kommandot
     rekonstrueras som `env_split(payload) + svans` (även nästlat, `sudo
     --user root env -S …`). Bildar det en merge-plats nekas det per samma
     command-string-gräns som `bash -c`; är payloaden inert (`env -S echo …`)
     bildas ingen plats och inget beslut avges — ingen sista-ords-/fast-
     lookahead-gissning och inget råtext-förbud, och vanliga env-wrappers och
     inert citerad data förblir tillåtna.
   - **Yttre skalet utvärderar substitutioner runt ett inert env-kommando.**
     Att returnera None direkt för en rekonstruerad env-argv utan merge-plats
     hoppade över den befintliga substitutionsskanningen. Men det YTTRE skalet
     utvärderar `$(…)`/`<(…)` INNAN env körs, så `env -S echo "$(gh pr merge …)"`,
     `env -S cat <(gh pr merge …)` och `env -S "env -u X echo" "$(gh pr merge …)"`
     mergar på riktigt fastän det rekonstruerade env-kommandot (echo/cat) är
     inert. Split-string-vägen kör nu den citatmedvetna
     substitutions-exekveringsskanningen på det yttre kommandot innan den drar
     slutsatsen "inert"; enkelciterade motsvarigheter (`'$(…)'`, `'<(…)'`) förblir
     inert data och returnerar None.
   - **env:s egen -S-delare är inte shlex, och skillnaden failade OPEN.** env
     tolkar `\_` som en ARGUMENTGRÄNS (ordgräns), så `gh\_pr\_merge` blir tre ord
     `gh pr merge` — medan `shlex.split` viker ihop det till den enda inerta token
     `gh_pr_merge` och recognizern returnerade None (fail-open). `-S`-payloaden
     delas nu med env:s egna regler (`_env_split_string`: `\_` separerar, env:s
     backslash-escaper, enkel-/dubbelcitat grupperar, `$`/`${…}` behålls ordagrant
     som oläst). Detta modellerar bara delning — ingen payload körs, inga sista
     ord gissas, ingen fast lookahead, ingen smalare målbild. Det tidigare
     påståendet att divergens alltid faller mot nekning var därmed falskt och är
     korrigerat.
   - **env delar på ALL ASCII-whitespace, inte bara space/tab.** Delaren
     separerar även på newline, CR, FF och VT, så `gh<newline>pr<newline>merge`
     (literala kontrolltecken) är en verklig `gh pr merge`; att bara scanna
     `" \t"` vek ihop det till en inert token (fail-open). Separator-mängden är
     nu hela `" \t\n\r\f\v"` i ociterat läge (citerad whitespace bevaras).
   - **Nästlade kommando-producerande former inuti en -S-payload eller en
     substitutionskropp.** En rekonstruerad `env -S`-payload kan själv vara
     ytterligare en `env -S 'gh pr merge'` (hela eller `\_`-fogade ord) eller en
     `bash -c "gh pr merge …"`; och en körande `$(…)`/`<(…)` kan ha en kropp som
     själv är en `env -S`-form (`$(env -S 'gh pr merge' …)`). Att platt-scanna
     rekonstruktionen respektive kroppen med enbart `_merge_sites` missade dem.
     Igenkänningen skiljer nu på TVÅ kontexter, för de utvärderas olika av
     operativsystemet: en SKALKOMMANDOSTRÄNG (`bash -c`-argument, substitutions-
     kropp, det yttre kommandot) tolkas av ett skal — `;`-operatorer, `$()`/`<()`,
     citat — via `_shell_command_merges`; en PLATT argv (det env exec:ar efter
     `-S`) körs UTAN skal — inga `;`-operatorer, inga substitutioner — via
     `_argv_merges`, som löser nästlade `env -S` (rekursivt, med env:s egen delare)
     och en `bash -c`-sträng, och annars bara räknar en merge om den upplösta
     binären SJÄLV inleder platsen (`echo ; gh …` där `;` är ett literalt argument
     till echo är alltså ingen merge). Rekursionen är djupbegränsad och failar
     stängt vid patologisk nästling; inert data (enkelciterade substitutioner,
     echo-payloads) är ingen merge och nästlad inert `echo` förblir tillåten.
   - **Hela kommandosekvensen bevaras — en senare inert env döljer inte en
     tidigare merge.** Den tidigare tvärnita-`return None` i split-string-grenen
     kastade bort `starts` och andra segment, så `gh pr merge … ; env -S echo` och
     `bash -c '…merge…' ; env -S echo` returnerade None trots en verklig merge i
     första segmentet. Grenen kortsluter inte längre: en körande substitution
     avvisas med sitt eget meddelande, och därefter avvisas varje merge var som
     helst i kommandot (env-rekonstruktionen, en `bash -c`, eller en vanlig
     `gh pr merge` i ett annat `;`-segment). Endast ett genuint inert helkommando
     ger inget beslut.
   - **env:s egen option-/escape-semantik i den rekonstruerade argv:n.** env
     OM-processar de uppdelade `-S`-orden som SIN EGEN argv (option först, sedan
     kommando), så en återinsatt `-u X`-option, en `#`-kommentar och `\c`-stopp
     kör alla `gh pr merge` och avvisas; rekonstruktionen prependas därför med
     `env` och löses som env skulle. env avkodar dessutom sina escaper INUTI
     dubbelcitat, så `bash -c "gh\_pr\_merge …"` (och `\t`-varianten) blir en
     verklig merge — `\_` blir ett mellanslag i argumentet som bash sedan delar.
     En kort optionskluster som INNEHÅLLER `-c` (`-c`, `-xc`, `-ce`, `-ec`) tar
     nästa ord som kommandosträng — `c` behöver inte ligga sist, eftersom bash:s
     `-c` är en flagga. Och `eval` i kommandoposition (t.ex. inuti `bash -c 'eval
     gh pr merge …'`) fogar samman sina operander och kör dem, så den etablerade
     eval-gränsen bevaras REKURSIVT i skalkommando-kontext (ingen godtycklig
     interpretator-analys, ingen payload körs).
   - **Uttalad kvarvarande gräns (citatmedveten `;` i platt argv):** ett
     enkelciterat semikolon som env skickar som ett LITERALT argument till echo
     (`env -S echo ';' gh pr merge …`) avvisas fortfarande konservativt, eftersom
     `_command_positions` läser `;` i post-shlex-ord utan citatkontext. Detta är
     en ÖVER-avvisning (tillgänglighet), inte ett fail-open, och är oförändrat
     sedan tidigare rundor; en citatmedveten segmentering är en separat ändring
     som väntar på granskarens slutliga, exakta bevis och inte gissas här.
   - **Ociterad namnexpansion (glob) ändrade argv osett — i alla struktur­
     slottar.** `g[h]` (binär), `gh p[r] merge` (underkommando), `gh pr m[e]rge`
     (verb) kan expandera till `gh`/`pr`/`merge`, och `--body **/*(.On)` kan
     expandera in i ett senare `--repo=other/repo`. Glob i binär-/underkommando-
     /verb-slotten markeras nu som oläst så en plats bildas och avvisas, och
     ociterad glob i argument avvisas — allt bedömt på en citat­medveten
     tokenvy (posix + icke-posix delning), så citerade globbar (`"g[h]"`)
     förblir ofarliga literaler.
   - **Reserverad skalgrammatik och processubstitution returnerade inget
     beslut.** `! gh …`, `if gh …; then …; fi`, `while gh …; do …; done` och
     `cat <(gh …)` gömde merge-platsen för kommandopositionsparsningen. Ett
     reserverat ord håller oss nu kvar i kommandoposition (ett senare `;`
     avvisas som skalkomplexitet), och en ociterad processubstitution som
     innehåller en verklig merge avvisas. Ofarlig text tillåts fortfarande,
     inklusive eko av enkelciterat `'$(gh pr merge 49)'`.
   - **En GATE-bärares påstådda runtime autentiseras FÖRE fail-closed.** En
     redigerad spoof från en obetrodd bidragsgivare ignoreras nu precis som sin
     oredigerade motsvarighet — annars kunde vem som helst redigera en
     kommentar med en falsk GATE-rad och DoS:a varje merge. En BETRODD,
     matchande, redigerad bärare failar fortfarande stängt.
   - **Raderingsgränsen hålls uttalad — inte bortarbetad.** Vi påstår INTE att
     varje GATE-redigering är upptäckbar och vi stänger INTE
     raderings-/textborttagnings-/TOCTOU-hålen. Upptäckt vilar på
     `updated_at != created_at`; en RADERAD (ej redigerad) kommentar lämnar bara
     listan och läses som en primärkälle-nolla, och läsvägen kan inte skilja
     "aldrig deklarerad" från "deklarerad och sedan raderad". En lokal muterbar
     markör löser det inte: den bor under samma continuity-rot som den raderande
     aktören kontrollerar.

   **Kvarvarande, ännu ouppfylld förutsättning (grind-raderingsresistens),
   uttalad separat från kodfixarna:** branch-protection är INTE en kontroll för
   detta — den styr brancher och refs, inte radering av issue-kommentarer, som
   är en separat behörighetsyta. Varje starkare garanti är en separat designad
   och verifierad auktoritet: minst en append-only-deklarationshistorik som
   fångar den INITIALA deklarationen, plus hantering av saknade händelser och
   fel. En logger som enbart prenumererar på `deleted`-webhooken räcker inte —
   GitHub återförsöker inte automatiskt misslyckade leveranser, så en tappad
   händelse förlorar tyst en radering, och en prenumeration fångar inget som
   föregick den. Detta är principal-policy- och App-behörighetsändringar; de är
   inte gjorda i denna kodrunda och får inte antas gjorda. Ingen ny lokal
   markör och ingen ny påstådd behörighetsgräns har införts.

   Primärkällor lästa av Codex 2026-09-10 (branch-protection styr brancher/refs;
   kommentarradering är ett separat REST-behörighetsområde; GitHub
   återförsöker inte misslyckade webhooks):
   <https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches>,
   <https://docs.github.com/en/rest/issues/comments>,
   <https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries>.
