# AZOM Produktstudio för MEKEDE

**Syfte** är att förbereda danska WooCommerce-produkter från [MEKEDEs katalog](https://www.mekede.com/) och låta en människa avgöra vad som får säljas.

**Målgrupp** är den som sköter azom.dk och den som installerar tillägget. Läs först [översikten över WooCommerce](../../docs/WOO_WORDPRESS.md) om du förvaltar koden. Som redaktör kan du börja direkt i [Produktstudion](https://azom.dk/wp-admin/admin.php?page=azom-mekede).

## Börja med en spelare

1. Öppna **Katalog**. Filtrera på bilmärke, kategori eller status och sök exempelvis efter `E87` eller källnummer `3480`. Länken **Visa bilder från MEKEDE** hämtar miniatyrer direkt från leverantören i din webbläsare. Bilderna kan innehålla reklam eller visa olika utrustning.
2. Öppna raden och jämför **Källunderlag** med leverantörens sida. Kontrollera produktkategori, passform och eventuella snarlika varor som redan finns i butiken. Ett namn som innehåller en bilmodell kan också avse en ram eller kabel.
3. Ange en AZOM-serie om du känner till den. Du kan lämna den tom. Ge flera modeller samma koppling under **Inställningar → Modellkopplingar & kategorier** med en rad per `källmodell = egen serie`. Hela ord i titel och källkategori kan matcha. Motstridiga träffar ger tom serie. Egna val på en enskild vara har företräde. Nya regler kan användas på nya, orörda rader. Befintliga utkast kräver egen granskning.
4. Välj **Skapa kostnadsfritt mallutkast** för att prova utan AI. Välj **Skapa AI-utkast** om du redan har anslutit en tjänst och aktiverat anrop. Arbetet fortsätter i **Kö & historik**. Ett nytt förslag för ett befintligt utkast måste godkännas innan det ersätter texten.
5. Öppna **Utkast & granskning**. Fyll i den konfiguration du faktiskt säljer och kontrollera danska rubriker, beskrivningar, SEO, bildtext och specifikationer. Rätta bilmärke, modell och år om källan är oklar. Vid universell passform kan alla tre bilfälten vara tomma. Välj rätt huvudbild och tryck **Använd vald huvudbild** även om originalet ser bra ut.
6. Fyll i ett positivt ordinarie pris i DKK och ett lagersaldo i hela enheter. Tomt saldo betyder okänt. Noll betyder att varan är slut. Spara pris och saldo i Produktstudion. Låt **Endast utkast** vara aktivt under arbetet.

För [exemplet BMW E87](https://www.mekede.com/MN-X/3480.html) visar samma sida flera minnesalternativ och originalsystem. Kontrollera bilens originalskärm, system och kontakt innan du sätter ihop en konfiguration. Bekräfta aldrig att alla kombinationer passar. Ett bildförslag kan ändra skärminnehåll, knappar och fästen. Välj ett original om du ser en avvikelse.

## Hitta fler produkter

- **Hämta nya modeller** söker i publika kategorier och på följande sidor. Den läser nya länkar, ändrade listtitlar och poster som är minst en vecka gamla. En fullständig inventering läser också om de övriga produktsidorna. Du kan lägga till en enskild länk på `www.mekede.com` när du känner till sidan.
- Varje numeriskt MEKEDE-ID motsvarar högst ett enkelt utkast. Två olika sidor kan ha samma namn. Antalet rader är aldrig en garanti för antalet säljbara konfigurationer. Dolda sidor och produkter i externa butiker ingår inte.
- Klicka på **Jämför** under ett namn för att se andra källsidor med samma titel, även utanför de valda filtren. Du ser produkttyp, kategori, källmapp, AZOM-serie om den är vald och aktuell status. Öppna en annan rad i en egen flik för att jämföra kontakterna. Även samma avlästa fakta och bildlänkar kan avse olika konfigurationer.
- **Tillbehör** kräver ett eget val. **Osorterat** behöver klassas innan du kan skapa utkast. Kontrollera alltid klassningen när titel och kategori inte säger samma sak.
- Markera upp till 24 rader åt gången. Du kan skapa utkast, ange en verifierad serie för rader som saknar ett eget val eller parkera produkter. Katalogens CSV-export följer samma filter. För pris och saldo finns en separat mall.
- En ändrad källa ger en ny granskningsuppgift för en länkad produkt. Jämför ändringarna innan du använder ett förslag. Källhämtningen uppdaterar aldrig automatiskt en publicerad vara och tolkar inte en försvunnen länk som slutsåld.

## Hitta rätt variant och följ ditt urval

1. Tryck på `/` i listan för att söka. Skriv exempelvis `BMW E87` och ange `2008` i **Årsmodell**. Det hittar även ett avläst intervall som omfattar 2008. Ett tomt eller tvetydigt intervall ger ingen årsträff. Sök på `#3480` för exakt MEKEDE-ID. I utkastlistan kan du även söka på den danska rubriken, artikelnumret eller WooCommerce-ID.
2. Använd **Flera varianter** när flera spelare delar titel. Under **Urval** kan du även välja namn som finns på både spelare och tillbehör. Välj **Jämför källsidor** och markera två till fyra rader på sidan. Med **Visa bara skillnader** ser du avvikande fält. Saknade specifikationer måste kontrolleras mot källan.
3. Välj **Spara i min lista** i katalogen eller på produkten. Listan hör till ditt WordPress-konto på den här sajten och rymmer 1 000 rader. Övriga filter gäller även i listan. Använd `J` och `K` utanför inmatningsfälten för nästa och föregående produkt i urvalet.
4. Välj **Ny tolkning av passform** för att kontrollera äldre titlar med förbättrad avläsning. En administratör kan bekräfta markerade rättelser av märke, modell och år för nya, orörda spelare. Den lokala kontrollen ändrar varken tidpunkten för senaste källhämtning eller någon WooCommerce-produkt.
5. Öppna **Utkast & granskning** och välj vad du vill slutföra, exempelvis **Saknar konfiguration** eller **Huvudbild att välja**. Öppna en rad för full kontroll. Den danska redigeraren visar en SEO-förhandsvisning och markerar fält som har ändrats direkt i WooCommerce. Granska före och efter innan du uttryckligen ersätter en sådan ändring. Ett annat fält kan sparas separat.

## Pris och lager i flera utkast

1. Öppna [Pris & lager](https://azom.dk/wp-admin/admin.php?page=azom-mekede&tab=pricing). Filtrera fram rätt produkter och kontrollera den valda konfigurationen. Pågående jobb och öppna förslag måste slutföras först.
2. Skriv värden direkt eller hämta sidans CSV-mall. Klistra in upp till 24 rader från Excel med tre kolumner i ordningen MEKEDE-ID, ordinarie pris i DKK och helt saldo. Använd tabbar eller semikolon, exempelvis `3480;2495,00;4`. Inkludera inga valuta- eller tusentalsavgränsare. Om samma ID finns två gånger eller ligger utanför sidan fylls ingen rad i.
3. Välj **Förhandsgranska ändringar**. En röd markering hjälper dig upptäcka en prisändring på minst 25 procent. Granska alla markerade rader och bekräfta. Du har 15 minuter på dig. **Ändra urvalet** för tillbaka värdena till formuläret. **Avbryt** gör den tidigare granskningen ogiltig.
4. Varje utkast kontrolleras igen. En ändrad rad hoppas över och övriga kan sparas. **Senaste priskvittot** sparas för dig i sex timmar. Kontrollera aktuella värden i WooCommerce om en rad saknar bekräftelse efter ett avbrott. Pristabellen kan aldrig publicera.

## Anslut ditt eget ChatGPT-konto

WordPress fortsätter sköta inloggningen till butiken. På azom.dk kan Codex använda ditt ChatGPT-konto för danska texter, SEO, bildtolkning och förslag till huvudbilder. Du behöver ett konto och en arbetsyta där OpenAI tillåter åtkomsten.

### Logga in i webbläsaren på azom.dk

1. Logga in i WordPress som Oscar och öppna [Inställningar → ChatGPT via Codex](https://azom.dk/wp-admin/admin.php?page=azom-mekede&tab=settings#mk-codex). Välj **Anslut med Codex**. Du behöver inget program på datorn.
2. Kopiera koden och välj **Öppna OpenAI i ny flik**. Ange koden på `auth.openai.com` och godkänn rätt konto och arbetsyta. Använd bara en kod som du själv nyss har begärt. Dela den aldrig i chatt, mejl eller med supporten. [Enhetsinloggning](https://learn.chatgpt.com/docs/auth#login-on-headless-devices) kan behöva aktiveras under säkerhet i ChatGPT eller av arbetsytans administratör.
3. Gå tillbaka till samma flik i Produktstudion inom 14 minuter. Kontrollera att det står **Ansluten** och att kontot stämmer. **Avbryt** stoppar ett pågående försök. Om du råkat ladda om sidan kan du begära en ny kod. Inloggningen startar inga produktjobb.
4. Klicka på **Välj Codex för text och bild** och välj **Modell för Codex**. Genvägen ändrar formuläret. Du sparar och aktiverar själv. Ange **Produkter per dag** och **Textjobb med ChatGPT per månad**.
5. Under **Huvudbilder** väljer du **Codex via ChatGPT**, markerar **Skapa en ny huvudbild från ett originalfoto** och fyller i **Bildförsök per dag** och **Bildförsök per månad**. För att prova på en produkt kan du sätta alla fyra gränser till 1 och låta automatiken vara avstängd. Med Codex för båda tjänsterna behövs ingen API-nyckel eller API-budget.
6. Markera **Tillåt AI-anrop inom mina gränser** och spara. Öppna ett befintligt utkast, välj ett original och klicka på **Föreslå en ny huvudbild**. Du kan lämna sidan medan bilden blir klar. Jämför bilderna i **Utkast & granskning**. Välj **Använd förslaget** för att byta bild i utkastet eller **Behåll tidigare utkast** för att avstå.

Codex körs på servern och sköter sin egen inloggning. WordPress får en maskerad kontoetikett och en lista över modeller med bildstöd. Bara Oscar har åtkomst till denna anslutning och kan starta manuella jobb med den. **Uppdatera modeller** kontrollerar kontot. **Koppla från Codex** tar bort serverns anslutning och stänger av AI och automatik om de använder detta konto. Vänta in en pågående bearbetning före frånkoppling. Efter ett kontobyte måste du välja modell på nytt.

### Alternativ med Windows-hjälpen

Detta är en separat anslutning som använder Produktstudions egen OAuth-registrering. Öppna den utfällbara delen för inloggningshjälpen om du vill använda den. Koden för den här hjälpen fungerar bara i hjälpen.

1. Packa upp **AZOM-ChatGPT-Windows.zip** på din egen Windows-dator. Kontrollera avsändaren och SHA-256 mot en betrodd kopia innan du startar **AZOM ChatGPT.exe**. Den levererade versionen är osignerad. Den behöver inga administratörsrättigheter. Källkod och en kort instruktion följer med.
2. Logga in som WordPress-administratör. Öppna [Inställningar → ChatGPT](https://azom.dk/wp-admin/admin.php?page=azom-mekede&tab=settings#mk-chatgpt). Klicka på **Fortsätt med ChatGPT**. Kopiera engångskoden till hjälpen inom tio minuter. Behåll WordPress-fliken öppen.
3. Tryck **Fortsätt med ChatGPT** i hjälpen. Välj rätt konto och arbetsyta hos OpenAI i den vanliga webbläsaren. Granska vad du ger åtkomst till. Ange aldrig ett ChatGPT-lösenord i WordPress eller i hjälpen.
4. Återgå till samma WordPress-flik. Kontrollera det maskerade kontot och välj **Bekräfta kontot**. Avbryt vid minsta tvekan. Inloggningen startar inga produktjobb.
5. Välj **ChatGPT via Windows-hjälpen** under **Text och bildtolkning**, sedan ditt konto och en modell med stöd för bilder och strukturerade svar. På sidor utan Codex heter valet **ChatGPT med OAuth**. Ange dagsgräns för produkter och månadsgräns för ChatGPT-jobb. Avmarkera nya huvudbilder om du vill använda enbart ChatGPT. Då kan API-gränsen stå på noll.
6. Välj **Tillåt AI-anrop inom mina gränser** och spara först när du vill starta. Prova på en produkt med automatiken avstängd. Den som anslöt kontot startar manuella ChatGPT-jobb. Automatik använder det valda kontot i bakgrunden.

Hjälpen använder [OpenAI:s lokala registrering](https://developers.openai.com/siwc/token-sharing-open-source/sign-in) med en återkoppling till `127.0.0.1` och en [krypterad överföring till den egna servern](https://developers.openai.com/siwc/token-sharing-open-source/self-hosted-vms). Endast ett slumpmässigt installations-id sparas på datorn av hjälpen. Servern har ett eget id, lagrar sessionen krypterad och sköter förnyelsen efteråt. Stäng hjälpen när du har bekräftat kontot. Återanslut ett sparat konto på dess egen rad. Du kan uppdatera modellistan eller koppla från där. Vid en avbruten överföring eller oklar återkallelse, kontrollera även [åtkomsten hos ChatGPT](https://chatgpt.com/settings/usage).

## Styr bilder och kostnader

| Val | Vad som behövs |
| --- | --- |
| Inventering och mallutkast | Inget modellkonto. Bilder för utkast läses från MEKEDE och sparas i WordPress. |
| Text och bildtolkning med Codex eller Windows-hjälpen | Anslutet konto, vald modell, gemensam månadsgräns för jobb och dagsgräns för produkter. Varje försök räknas som ett jobb. Kvot och eventuella krediter hos OpenAI beror också på modell och mängd material. |
| Text och bildtolkning med OpenAI API | Separat projektnyckel, vald textmodell, positiv månadsbudget i USD och dagsgräns. |
| Nya huvudbilder med Codex | Ett originalfoto, ett anslutet konto med stöd för bildgenerering, vald Codex-modell, aktiverad bildgenerering och två positiva gränser för bildförsök. Varje försök räknas, även vid fel. |
| Nya huvudbilder med OpenAI API | Ett originalfoto, aktiverad bildgenerering, en bildmodell och API-budget i USD. En separat bildnyckel behövs om texten går via Codex eller Windows-hjälpen. Vid API för text kan samma nyckel användas. |

[Codex inbyggda bildverktyg](https://learn.chatgpt.com/docs/image-generation?surface=cli) använder `gpt-image-2` och delar kvot med annat Codex-arbete. Ett jobb med en bild kan förbruka kvoten betydligt snabbare än ett textjobb. Kontrollera även [kontots användning](https://chatgpt.com/settings/usage). Ett misslyckat Codex-jobb växlar aldrig till API-betalning.

**Väntar på bild från Codex** betyder att kön har skickat originalet. Statuskontroller räknas aldrig som nya bildförsök. Öppna **Kö & historik** om det tar lång tid. Resultatet väntar i serverminnet i högst en timme från start. En omstart, en längre paus eller ett kontobyte kan göra att förslaget försvinner. Kontrollera journalen innan du beställer en ny bild. Att avbryta ett redan skickat jobb återställer inte förbrukad kvot.

Produktunderlag och upp till fyra referensbilder kan gå till textmodellen. Bildmodellen får ett originalfoto. Koden hämtar inga kunddata eller beställningar för detta. Kontrollera att bilderna inte visar personuppgifter. Importerade bilder återkodas till JPEG. WordPress-bilagorna är privata tills de väljs för en publicerad produkt. Den som känner till en exakt filadress under `uploads` kan fortfarande läsa filen på en vanlig webbserver. Använd aldrig konfidentiella bilder.

**Förbered spelare med status Ny automatiskt** kan omfatta alla nya rader i den befintliga katalogen. Välj bara framtida modeller om du vill börja från och med när inställningarna sparas. Du kan begränsa arbetet till vissa bilmärken och kräva både en vald serie och en avläst passform. Klicka på **Prova regler och urval** för att se antal produkter, exempel och regelkrockar innan du sparar. Testet gör inga AI-anrop. Automatiken tar en spelare i taget, nyast först.

Grupper visar uppskattat utrymme före start. Under **Kö & historik** kan en administratör stoppa återstående produkter. Kontofel och kvotstopp kan pausa gruppen. Redan färdig text kan fortfarande bli ett utkast. Ett valt foto som saknas ersätts aldrig av en annan bild vid bildgenerering. Om du byter texttjänst medan en Codex-bild framställs kan samma bildkonto fortfarande hämta resultatet. Byte av modell, konto eller API-nyckel kan kräva att du startar om andra väntande jobb manuellt.

Kostnadsjournalen räknar per kalendermånad och dag i butikens tidszon. Dagsgränsen avser olika produkter. Nya försök för en produkt kan använda fler anrop. API-budgeten bygger på en reservation före anrop och en uppskattad kostnad efteråt. En osäker kostnad räknas som förbrukad. Om kostnaden överskrider reservationen pausas kön. Gränsen gäller bara tilläggets journal. Kontrollera även användningen och sätt lämpliga gränser hos tjänsteleverantören.

## När något behöver åtgärdas

| Händelse | Gör så här |
| --- | --- |
| Kön står still | Kontrollera paus, senaste aktivitet och WP-Cron under **Kö & historik**. Ett arbete kan invänta leverantörens nästa tillåtna hämtning. |
| Leverantörens sida saknas | Kontrollera källänken och försök sedan igen i kön. Återkommande fel på flera sidor kan tyda på att MEKEDE har ändrat sidmall. |
| AI-jobb avbröts | Kontrollera användningen hos tjänsten innan du försöker igen på produkten. Osäkra modellförfrågningar spelas aldrig upp automatiskt. Ett mallutkast kan finnas kvar med felmarkering. |
| Konto eller modell slutade fungera | Kontrollera **Inställningar**, uppdatera modellistan eller återanslut. Efter kontroll kan du återställa AI-stoppet i kön. Misslyckade produkter måste du själv köa på nytt. |
| Utkastet har ändrats | Ladda om och jämför med senaste versionen. En ändring i en annan flik kan göra ett tidigare godkännande inaktuellt. |
| Du vill stoppa allt | Tryck **Pausa kön**. Ett redan påbörjat externt anrop kan avslutas. Stäng av AI och automatik i inställningarna om du vill återuppta bara inventering. |

## Publicering vid ett senare tillfälle

Läget **Endast utkast** är förvalt. Att skapa ett utkast, ansluta ett konto, fylla i pris eller välja bild publicerar ingenting. Låt läget vara låst tills butikens ansvariga uttryckligen har beslutat om försäljning.

När butiken är redo kan en administratör tillåta manuell publicering under **Inställningar**. Stäm av artikelnummer, URL, kategori, möjliga dubbletter, passform, konfiguration, dansk text, SEO, bilder, pris och lagersaldo. Lämna kampanjpriser och restorder avstängda inför första publicering. En administratör med rätt att publicera produkter måste granska och godkänna den aktuella versionen i Produktstudion. Det finns ingen masspublicering. När du vill kan du låsa tillbaka läget för kommande produkter.

## Installation och drift

För webbinloggningen på azom.dk behövs även [den lokala Codex-tjänsten](../../infrastructure/mekede-codex/README.md). WordPress-paketet innehåller enbart klienten för tjänsten. Övriga anslutningar och mallutkast fungerar även utan tjänsten.

Installera den byggda ZIP-filen för **azom-mekede** som ett vanligt WordPress-tillägg på en enskild webbplats. Windows-hjälpen hör hemma på den egna datorn. Aktivera WooCommerce först. Använd WordPress 6.5 eller senare, PHP 8.1 eller senare med DOM, mbstring och GD med JPEG, InnoDB och stöd för databaslås. OAuth kräver HTTPS på azom.dk, Sodium och OpenSSL. Kontrollera att WooCommerce använder DKK och lagerhantering.

Inställningar och kontoanslutning kräver administratörsbehörighet. Redaktörer som arbetar i studion behöver kunna hantera WooCommerce, redigera produkter och ladda upp filer. Schemaläggaren använder WP-Cron för kön varje minut. Daglig inventering får den första körtiden klockan 03.15 i webbplatsens tidszon och upprepas därefter med ett dygns intervall. Besökstrafik eller en extern anropare behövs för att WP-Cron ska köra.

Servern kan använda `AZOM_MEKEDE_DRAFT_ONLY` för ett tvingande utkastläge och `AZOM_MEKEDE_KILL` för ett nödstopp. Båda ska vara booleska värden. `AZOM_MEKEDE_TEXT_KEY` och `AZOM_MEKEDE_IMAGE_KEY` kan ersätta nycklar som sparats i administratörsvyn. Lägg aldrig nycklar i källkod eller loggar. Skydda WordPress-konfiguration och databasbackuper. Byte av webbplatsadress eller WordPress säkerhetsnycklar kan kräva ny inloggning och nya API-inställningar.

Säkerhetskopiera databas, uppladdningar och tillägg före uppgradering. Pausa kön och låt pågående arbete avslutas innan du byter version. Återgå vid behov till en tidigare kontrollerad version med kompatibelt databasschema och kontrollera utkastläget igen. Avaktivering tar bort schemalagda körningar men behåller data, inklusive kopplingar och krypterade inställningar. Även spärrarna mot publicering upphör om tillägget avaktiveras. Koppla från konton och radera sparade nycklar innan permanent avveckling.
