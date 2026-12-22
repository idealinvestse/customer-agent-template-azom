# Azom Tak 1.2.0

**Syfte** – Anpassa WooCommerces orderbekräftelse på azom.dk och granska ändringar med exempelordrar.  
**Målgrupp** – Butiksansvariga med behörigheten `manage_woocommerce` och den som installerar tillägget.  
**Läs först** – [WordPress-drift](../../docs/WORDPRESS_OPS.md) och [driftmanual för staging](../../docs/runbooks/wp-ops-staging-mirror.md).

## Arbeta i Tacksida

Öppna **Tacksida** direkt i WordPress vänstermeny intill Kontaktsida och Bilfinder. Du kan också välja **Redigera tacksidan** under Tillägg.

1. Välj **Kundens språk**. Danska är förvalt. Norska är bokmål. Valet gäller hela tacksidan i den här butiken, även när en kund öppnar en äldre order. Det ändrar varken valuta, beställning eller ordermejl.
2. Välj **Redigera och visa** för att arbeta med en språkversion utan att byta språk för kunderna. Öppna **Bekräftelse** och välj orderläge för att ändra statusmärke, rubrik och ingress. Kontrollera särskilt väntande, misslyckad och återbetald order.
3. Välj vilka delar som ska synas. Flytta kort med upp- och nedknapparna. Färger, placering och synlighet gäller båda språken. För logotyp och illustration kan användare med uppladdningsbehörighet välja bilder i mediebiblioteket.
4. Redigera texter och lokala sökvägar för respektive språk. Använd exempelvis `/contact/`. Externa adresser som `https://example.org/` avvisas. Tomma fält använder standardvärdet. Kontrollera att guider, kontakt, villkor och butik leder rätt.
5. Kontrollera **Förhandsvisning** på liten mobil, mobil, surfplatta och dator med fysisk och digital vara. Den visar syntetiska data och kör inga köp- eller betalningskrokar. Butikens tema, skatter, betalningsinstruktioner och andra tillägg kan påverka det verkliga resultatet.
6. **Spara ändringar** uppdaterar båda språkversionerna. **Återställ** gäller texter och länkar för valt redigeringsspråk. **Ångra** återgår till de senast inlästa inställningarna. Vid en samtidig ändring behöver du ladda om sidan innan du kan spara igen.

## Egna sektioner och orderuppgifter

- Öppna **Ordersammanfattning** för att sortera de fyra uppgifterna med pilarna. Dolda fält hoppas över.
- **Egen sektion 1–3** är avstängda från början. Välj placering ovanför eller under orderdetaljerna eller i kortkolumnen. Sektioner i samma läge följer nummerordningen.
- Välj orderläge, order med eller utan frakt och utseende. För installationshjälp kan du välja **Betalda och slutförda**, **Med frakt** och länka knappen till `/opsaetningsvejledning/`. För betalningshjälp kan du välja **Misslyckad betalning** och länka till `/contact/`.
- Ange rubrik, text och eventuell knapp separat per språk. Utelämna både knapptext och sökväg för att utelämna knappen. En sektion utan innehåll på det valda språket visas inte. Kontrollera resultatet genom att välja motsvarande orderläge och vara i förhandsvisningen.
- Guidens standardlänk är `/opsaetningsvejledning/`. Integritetslänken använder den sida som valts i WordPress eller `/privatlivspolitik/` när den saknas.

## Installation och kontroll

- Paketet ersätter `azom-tak/azom-tak.php` från 1.0.0. PHP 8.1+ och WooCommerce krävs. Spara det tidigare paketet och säkerhetskopiera inställningarna före uppgradering. Alternativet `azom_tak_settings` sparas per webbplats.
- Installera först på en separat, skyddad stagingkopia med testbetalning, stoppad utgående e-post och blockerade annonshändelser. Kontrollera miljön innan du laddar upp zip-filen under **Tillägg**. Undanta kassan och orderbekräftelsen från sidcache och CDN.
- Installera WordPress- och WooCommerce-översättningar för `da_DK` och `nb_NO` för systemmeddelanden. Kontrollera även namn på produkter, leveranssätt och betalningsmetoder som kommer från butiken eller betalningsleverantören.
- Testa gästverifiering, inloggad kund, fel kund, saknad eller felaktig nyckel, kupong, moms, digital nedladdning, nekad betalning, ombetalning, mobil och utskrift. WooCommerce styr orderåtkomst, belopp, tillgängliga nedladdningar och betalningsadress. Att dölja ordertabellen är ett visningsval. Dolda fakturerings- och leveransadresser utelämnas från tilläggets kundmall.
- Verifiera befintliga samtyckesregler och spårning separat efter godkänd staginggranskning och publiceringsbeslut. Kontrollera CookieYes med ja, nej och uteblivet svar samt deduplicering i Google och Meta efter omladdning. Site Kits köpkrok filtreras fortfarande för att undvika dubbla köp. Detta kan påverka GA4. Inga annonskonton konfigureras av tillägget.
- Vid fel kan du avaktivera tillägget för att återgå till temats mall. Kontrollera kassaflödet igen.

## Lokalt test

Kör `php tests/wp/azom_tak_smoke.php` från projektroten. Förväntat resultat är 12 godkända order- och samtyckesfall, 32 förhandsvisningar samt 16 scenarier med villkorade sektioner. Testet använder ersättningar för WordPress och WooCommerce.
