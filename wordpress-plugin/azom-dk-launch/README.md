# AZOM Danmark – Butiksuppgifter

**Syfte**  
Samla bekräftade bolagsuppgifter, den danska butiksadressen och lanseringskontroller i WordPress.

**Målgrupp**  
Butiksansvariga och administratörer för azom.dk.

**Läs först**  
[Nuläge](../../docs/CURRENT_STATE.md) · [WordPress-drift](../../docs/WORDPRESS_OPS.md) · [Dansk lansering](../../docs/runbooks/wp-market-launch-dk.md)

## Användning

Öppna [WooCommerce → Danmark](https://azom.dk/wp-admin/admin.php?page=azom-dk-launch). Länken finns också i WordPress översikt. Administratören behöver både `manage_options` och `manage_woocommerce`. Publicering kräver dessutom rätt att redigera och publicera integritetssidan.

1. Jämför registreringsbeviset med bolaget på den publicerade integritetssidan. Befintliga uppgifter kan visas som underlag för granskning. En kontorsadress kan skilja sig från bolagets registrerade adress. Kundernas returadress ligger utanför formuläret.
2. Fyll i namn, land, organisationsnummer eller CVR, e-post och adress. Momsnummer är valfritt. Spara ett utkast vid behov. Ett utkast är bara synligt för behöriga administratörer.
3. Välj att behålla nuvarande butiksadress, kopiera en dansk bolagsadress eller lägga in en separat dansk butiksadress. Valet påverkar endast gatufälten, postnummer och ort. Ett utländskt bolag kan publiceras utan att butikens danska basland ändras.
4. Välj PDF-fakturor om bolaget ska stå som avsändare där. Integrationen använder standardfält i WooCommerce PDF Invoices & Packing Slips. Uppdateringen avser avsändare, adress, e-post, registreringsnummer, momsnummer och en eventuell kopierad norsk sidfot. Kontrollera ett förhandsgranskat dokument innan du använder mallen.
5. Kontrollera förhandsvisningen. Bekräfta och välj **Publicera och använd**. Granska [integritetssidan](https://azom.dk/privatlivspolitik/), [villkoren](https://azom.dk/terms-of-use/) och sidfoten. Ett nytt utkast ändrar inget som redan är publicerat.

Formuläret bekräftar format och obligatoriska fält. Den som publicerar ansvarar för kontroll av bolag, skatteregistrering, adress, personuppgiftsansvar och innehåll.

## Omfattning och skydd

Tilläggsversion 1.0.2 använder PHP 8.1 med mbstring, WordPress 6.9 eller senare och WooCommerce. Endast azom.dk, www.azom.dk samt staging.azom.dk omfattas.

- Utkast och publicerad profil ligger i `azom_dk_business_draft` och `azom_dk_business_profile` utan automatisk laddning. WordPress-nonce, behörigheter och en kontrollsumma för den öppnade versionen skyddar sparning. Ändringar av företagsavsnittet på annat håll avbryter publiceringen. WordPress lagrar den nya texten i den befintliga sidans innehåll.
- Sidfoten och villkoren använder de danska temanycklarna efter `azom-dk-privacy`. [AZOM DK SEO](../azom-dk-seo/README.md) tillhandahåller reservvisning för den äldre sidfoten. Leveransvillkor i sökdata läggs bara till på villkorssidan med en bekräftad heltäckande dansk fri fraktzon.
- Panelen hämtar lokal status vid sidvisning. Inga nycklar eller externa konto-ID:n visas. Google for WooCommerce-taggen hålls avstängd medan den lokala Merchant Center-konfigurationen är ofullständig. Slutför den först efter kontroll av konto, domän, länder, pris och samtycke.
- Kustom hanteras separat i betaltillägget. Ingen knapp här aktiverar betalning, startar synk eller öppnar butiken.
- Samtyckesvalen sköts av CookieYes. Sidfoten och integritetssidan visar en [knapp för ändrade val](https://www.cookieyes.com/documentation/add-revisit-consent-button-footer/). När Site Kit redan har konfigurerat samma annons-ID tas bara temats identiska standardanrop bort. [Google rekommenderar ett konfigurationsanrop per tagg](https://developers.google.com/tag-platform/gtagjs/configure).
- Vid avaktivering ligger sparade WordPress- och WooCommerce-värden kvar. Kontrollera de fasta adressraderna i integritetstillägget innan du avaktiverar, eftersom temats dynamiska koppling då upphör.

## Verifiering

Kör `python -m pytest tests/wp/test_azom_dk_launch.py tests/wp/test_azom_dk_seo.py tests/test_i18n_engine.py`. Prova publicering med syntetiska uppgifter i en separat installation. Granska att direktredigerad sidtext bevaras, att två samtidiga formulär hanteras och att fel inte ändrar vare sig bolag eller kassa.
