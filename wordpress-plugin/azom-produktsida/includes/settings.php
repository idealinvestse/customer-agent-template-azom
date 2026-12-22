<?php
namespace Azom\Product;
defined('ABSPATH') || exit;

const CAP = 'manage_woocommerce';
const OPTION = 'azom_produkt_v1';
const LAYOUTS = ['original'=>'Original', 'focus'=>'Fokus', 'kit'=>'Paket', 'studio'=>'Studio'];
const LANGS = ['da'=>'Danska', 'nb'=>'Norska (bokmål)'];
const BUTTONS = [
    'single'=>'Endast varukorg', 'advice'=>'Varukorg och passformshjälp',
    'fast'=>'Varukorg och köp nu', 'pair'=>'Varukorg och tillbehör',
];
const RECOMMENDATIONS = [
    '300010'=>'CarPlay och Android Auto', '300420'=>'Premium DSP',
    '201016'=>'DAB+', '201014'=>'Kabelansluten backkamera',
    '201018'=>'Frontkamera', '201017'=>'Däcktrycksövervakning',
    '201020'=>'OBD2-adapter', '201022'=>'Adapter för originalkamera',
];
const PROFILE_FIELDS = [
    'buttons'=>['Köpknappar', BUTTONS],
    'design'=>['Knappstil', ['green'=>'Grön', 'ink'=>'Mörk', 'outline'=>'Vit med ram']],
    'sticky'=>['Köprad vid skroll', ['mobile'=>'På mobil','all'=>'Alla skärmar','off'=>'Av']],
    'mobile'=>['Mobilens första vy', ['buy'=>'Köp i fokus','compact'=>'Namn, bild och köp','price'=>'Bild, namn och köp','photo'=>'Stor bild och säljpunkter']],
    'thumbnails'=>['Bildväljare', ['row'=>'Under bilden','rail'=>'Till vänster på dator','dots'=>'Endast pilar och antal']],
    'heading'=>['Produktrubrik', ['auto'=>'Dela upp lång rubrik','full'=>'Hela produktnamnet']],
    'summary'=>['Säljpunkter', ['auto'=>'Från beskrivningen','excerpt'=>'Från korttexten','off'=>'Dölj']],
    'points'=>['Antal säljpunkter', [2=>'2',3=>'3',4=>'4',5=>'5',6=>'6']],
    'extras'=>['Tillbehör', ['open'=>'Öppen lista vid köp','grid'=>'Öppet bildrutnät under köp','fold'=>'Hopfälld lista','off'=>'Dölj']],
    'limit'=>['Antal tillbehör', [1=>'1',2=>'2',3=>'3',4=>'4',5=>'5',6=>'6',8=>'8',12=>'12']],
    'add'=>['Köp av tillbehör', ['bundle'=>'Välj och köp tillsammans','quick'=>'Lägg till separat när möjligt','detail'=>'Öppna produktsidan']],
    'films'=>['Filmer', ['before'=>'Ovanför beskrivningen','after'=>'Under beskrivningen','off'=>'Dölj']],
    'description'=>['Beskrivning', ['clean'=>'Läsanpassad','standard'=>'Enkel löptext']],
    'reviews'=>['Kundomdömen', ['both'=>'Kort omdöme och hela listan','full'=>'Endast hela listan','off'=>'Dölj']],
    'radius'=>['Hörn', [0=>'Raka',8=>'Lätt rundade',16=>'Rundade',24=>'Mjuka']],
];
const SCENES = [
    ''=>'Produktsida','quick'=>'Tillbehör i snabbvy','review'=>'Granska och ändra val',
    'gallery'=>'Bildvisare med förstoring','filter'=>'Filtrerade tillbehör','picker'=>'Produktval i köpöversikten',
    'description'=>'Produktbeskrivning','inline'=>'Tillval från produkttexten',
    'cameras'=>'Kontroll av två kameraval','bundle'=>'Köpknapp och delpriser','quantity'=>'Två exemplar',
    'fit'=>'Bilmodeller','saved'=>'Min bil i Bilfinder','terms'=>'Frakt och retur','added'=>'Efter tillägg i varukorgen',
];
const TOGGLES = [
    'mobile_fold'=>'Samla miniatyrerna bakom bildräknaren i Köp i fokus',
    'mobile_direct'=>'Lägg i varukorgen direkt från köpraden när alla val är klara',
    'mobile_picker'=>'Välj färg, modell eller typ i köpöversikten utan att lämna tillbehören',
    'mobile_early'=>'Visa pris och genväg när köpknappen ligger nedanför skärmen',
    'mobile_extras'=>'Visa tillbehörslistan före säljpunkterna i Köp i fokus',
    'field_buttons'=>'Visa enkla färg- och modellval som knappar i stället för en vallista',
    'tap_zoom'=>'Öppna stor bild vid tryck på produktbilden när zoom är aktiv',
    'detail_zoom'=>'Förstora upp till 3 gånger, flytta bilden och bläddra i bildvisaren',
    'mobile_images'=>'Använd lättare kopior av huvudbilden på mobil när de finns',
    'desktop_columns'=>'Visa långa listor med bilmodeller, specifikationer och paketinnehåll i två spalter på dator',
    'lazy_related'=>'Ladda bilder på relaterade produkter först när de närmar sig skärmen',
    'jump_extras'=>'Genväg med antal tillbehör vid rubriken',
    'extra_filter'=>'Filtrera efter behov från fem tillbehör och minst två grupper',
    'explain_extras'=>'Kort förklaring vid varje tillbehör',
    'quickview'=>'Snabbvy med bild, detaljer och val av tillbehör',
    'compare_price'=>'Visa totalen före frakt med eller utan tillbehöret i snabbvyn',
    'optional_tags'=>'Märk DAB+ och CarPlay / Android Auto som tillval när beskrivningen säger det',
    'inline_extras'=>'Öppna valbara tillbehör direkt från tillvalsmärkningar och DAB+-priset i texten',
    'camera_check'=>'Påminn om både en ny backkamera och en adapter för originalkameran har valts',
    'breakdown'=>'Visa valda varor, delpriser och möjlighet att ta bort enstaka val',
    'bundle_label'=>'Använd texten för köp med tillbehör även på huvudknappen när kunden gjort tillval',
    'review_sheet'=>'Öppna valen direkt från köpraden med möjlighet att ändra antal och ångra borttagning',
    'quantity_total'=>'Visa totalsumma under antal vid köp av flera exemplar utan tillbehör',
    'added_details'=>'Visa antal, produkt, val och antal tillbehör i bekräftelsen på produktsidan',
    'cart_choices'=>'Visa val av färg, modell och typ från produktsidan i minikorg, varukorg och kassa',
    'fit_dialog'=>'Öppna bilmodeller vid köpet utan att lämna köpsektionen',
    'saved_car'=>'Genväg från Bilfinders Min bil till sökbara modellistor i snabbvyn',
    'car_topic'=>'Förvälj bilkompatibilitet på Azoms kontaktsida vid frågor om passform',
    'year_help'=>'Länk för att bekräfta årsmodell vid öppna intervall eller krav på kontakt',
    'terms_sheet'=>'Visa frågor om frakt och retur utan att lämna produkten',
    'iso_cable'=>'Koppla modellrader med 52-poligt uttag till rätt kabel för MX4',
    'colour_help'=>'Hjälp när färguppgifter saknas eller skiljer sig från köpvalen',
    'sku'=>'Artikelnummer', 'stock'=>'Lagerstatus', 'rating'=>'Betyg vid rubriken',
    'chips'=>'Egenskaper från namnet', 'details'=>'Länk till beskrivningen',
    'specs'=>'Synliga WooCommerce-attribut', 'help'=>'Hjälp och köpvillkor', 'related'=>'Temats relaterade produkter',
    'copy'=>'Kopiera produktlänk', 'zoom'=>'Bildförstoring', 'steps'=>'Plus och minus vid antal',
    'smart_links'=>'Rätta kända produktlänkar och kontaktadressen för ramval',
    'live_prices'=>'Visa butikens aktuella pris vid kända DAB+-hänvisningar',
    'contents'=>'Genvägar till rubriker i långa beskrivningar',
    'compatibility'=>'Länk till bilmodeller och kända begränsningar vid köp',
    'model_search'=>'Sök i billistor med minst fem rader',
];
const LONG_LABELS = ['hint','advice','check_models','camera_note'];
const COPY = [
    'cart'=>['Lägg i varukorg','Læg i kurv','Legg i handlekurven'],
    'now'=>['Köp nu','Køb nu','Kjøp nå'],
    'fit'=>['Passformshjälp','Passer den til min bil?','Passer den til bilen min?'],
    'advice'=>['Hjälptext','Send os bilmærke, model, årgang og gerne et billede af instrumentbrættet. Så hjælper vi dig med at vælge.','Send oss bilmerke, modell, årsmodell og gjerne et bilde av dashbordet. Så hjelper vi deg med å velge.'],
    'contact'=>['Kontaktknapp','Spørg os','Spør oss'],
    'extras'=>['Tillbehör','Tilbehør','Tilbehør'],
    'filter_all'=>['Alla tillbehör','Alle','Alle'],
    'filter_media'=>['Ljud och mobil','Lyd og mobil','Lyd og mobil'],
    'filter_camera'=>['Kameror och kameraadaptrar','Kamera','Kamera'],
    'filter_equipment'=>['Övrig utrustning','Øvrigt','Annet'],
    'filter_reset'=>['Visa alla tillbehör','Vis alle','Vis alle'],
    'hint'=>['Text vid tillbehör','Tjek stik og bilmodel før køb.','Sjekk kontakt og bilmodell før kjøp.'],
    'unit'=>['Antal per valt tillbehör','Ét stk. pr. valgt tilbehør.','Ett stk. per valgt tilbehør.'],
    'add'=>['Lägg till tillbehör','Tilføj','Legg til'],
    'choose'=>['Välj tillbehör','Vælg','Velg'],
    'selected'=>['Valt tillbehör','Valgt','Valgt'],
    'factory'=>['Originalkamera','Til fabriksmonteret bakkamera','Til fabrikkmontert ryggekamera'],
    'with_player'=>['Kräver spelare','Bestilles sammen med bilradioen','Bestilles sammen med bilradioen'],
    'total'=>['Ungefärlig totalsumma','I alt før fragt','Totalt før frakt'],
    'bundle'=>['Köp med tillbehör','Læg valgte i kurv','Legg valgte i handlekurven'],
    'selection'=>['Dina val','Dit valg','Ditt valg'],
    'undo'=>['Ångra borttagning','Fortryd','Angre'],
    'removed'=>['Borttaget tillbehör','Fjernet','Fjernet'],
    'edit_choice'=>['Ändra produktval','Skift valg','Endre valg'],
    'with_extra'=>['Total med tillbehöret','Med tilvalget før fragt','Med tilvalget før frakt'],
    'without_extra'=>['Total utan tillbehöret','Uden tilvalget før fragt','Uten tilvalget før frakt'],
    'optional'=>['Märkning av tillval','tilvalg','tilvalg'],
    'camera_note'=>['Påminnelse vid två kameraval','Du har valgt både et nyt bakkamera og en adapter til bilens originale kamera. Tjek, om du har brug for begge dele.','Du har valgt både et nytt ryggekamera og en adapter til bilens originale kamera. Sjekk om du trenger begge deler.'],
    'options'=>['Gå till variantval','Vælg variant','Velg variant'],
    'checking_choices'=>['Variantval laddas','Henter valgmuligheder…','Henter valgmuligheter…'],
    'choose_colour'=>['Gå till färgval','Vælg farve','Velg farge'],
    'choose_model'=>['Gå till modellval','Vælg model','Velg modell'],
    'choose_type'=>['Gå till typval','Vælg type','Velg type'],
    'amount_error'=>['Ogiltigt antal','Tjek antal','Sjekk antall'],
    'gallery_toggle'=>['Visa eller dölj miniatyrer','Vis eller skjul miniaturebilleder','Vis eller skjul miniatyrbilder'],
    'gallery_detail'=>['Hjälp i bildvisaren','Tryk på billedet for at zoome ind','Trykk på bildet for å zoome inn'],
    'gallery_move'=>['Hjälp vid förstoring','Træk for at flytte billedet','Dra for å flytte bildet'],
    'pending'=>['Köp pågår','Lægger i kurven…','Legger i handlekurven…'],
    'remove'=>['Ta bort ett val','Fjern','Fjern'],
    'info'=>['Öppna snabbvy','Se detaljer','Se detaljer'],
    'full'=>['Öppna produktsida','Se hele produktet','Se hele produktet'],
    'all_models'=>['Alla bilmodeller','Hele listen i beskrivelsen','Hele listen i beskrivelsen'],
    'check_models'=>['Kontrollera passformen','Tjek årgang, stik og eventuelle adapterkrav i den relevante række.','Sjekk årsmodell, kontakt og eventuelle adapterkrav i den aktuelle raden.'],
    'see_cable'=>['Genväg till 52-polig kabel','Se 52-polet kabel','Se 52-polet kabel'],
    'colour'=>['Färg utan variantval','Spørg os om farven før køb','Spør oss om fargen før kjøp'],
    'added'=>['Köpbekräftelse i varukorg','Lagt i kurven','Lagt i handlekurven'],
    'basket'=>['Till varukorg','Se kurv','Vis handlekurv'],
    'checkout'=>['Till kassan','Gå til kassen','Gå til kassen'],
    'description'=>['Produktfakta','Beskrivelse','Beskrivelse'],
    'cars'=>['Passande bilar','Se bilmodeller','Se bilmodeller'],
    'search'=>['Sök i billista','Søg i modellisten','Søk i modellisten'],
    'search_hint'=>['Exempel i sökfält','Model eller årgang','Modell eller årsmodell'],
    'search_empty'=>['Inga träffar','Ingen rækker fundet. Spørg os om din bil.','Ingen treff. Spør oss om bilen din.'],
    'find_saved'=>['Genväg från Min bil','Find min bil i listen','Finn bilen min i listen'],
    'confirm_year'=>['Kontrollera årsmodell','Få årgangen bekræftet før køb','Få årsmodellen bekreftet før kjøp'],
    'clear'=>['Rensa sökning','Vis alle','Vis alle'],
    'features'=>['Funktioner','Funktioner','Funksjoner'],
    'specifications'=>['Specifikationer','Specifikationer','Spesifikasjoner'],
    'included'=>['Förpackning','Med i pakken','I pakken'],
    'important'=>['Viktigt','Vigtigt før køb','Viktig før kjøp'],
    'films'=>['Filmer','Se hvordan det virker','Se hvordan det fungerer'],
    'terms'=>['Köpvillkor','Fragt og retur','Frakt og retur'],
    'terms_full'=>['Läs alla villkor','Se alle handelsbetingelser','Se alle kjøpsvilkår'],
    'guide'=>['Instruktioner','Vejledninger','Veiledninger'],
    'reviews'=>['Kundomdömen','Kundeanmeldelser','Kundeanmeldelser'],
    'back'=>['Tillbaka till köp','Gå til køb','Gå til kjøp'],
];
const PRODUCT_TEXT = [
    'title'=>['Kort visningsnamn',140], 'subtitle'=>['Underrubrik',260], 'intro'=>['Ingress',400],
    'highlights'=>['Egna säljpunkter, en per rad',900],
    'fit'=>['Passform eller viktigt före köp',450],
    'extra_title'=>['Rubrik för ett extra avsnitt',90],
    'extra_body'=>['Tillägg under beskrivningen, till exempel installationsråd',2400],
    'body'=>['Egen beskrivning som ersätter butikstexten i den här vyn',18000],
    'extra_line'=>['Kort förklaring i tillbehörslistan',120],
    'extra_info'=>['Beskrivning i snabbvyn',650],
];
const PATHS = [
    'contact'=>['Kontakt','/contact/'], 'terms'=>['Villkor','/terms-of-use/'],
    'guide'=>['Guider','/instruktioner/'],
];

function profile(string $layout): array {
    $base = [
        'buttons'=>'advice','design'=>'green','sticky'=>'mobile','mobile'=>'buy','thumbnails'=>'row','heading'=>'auto',
        'summary'=>'auto','points'=>'3','extras'=>'open','limit'=>'8','add'=>'bundle',
        'films'=>'after','description'=>'clean','reviews'=>'both','radius'=>'16',
        'accent'=>'#477a2c','background'=>'#f7f8fa',
    ] + array_fill_keys(array_keys(TOGGLES), true);
    $base['copy'] = false;
    return match ($layout) {
        'kit'=>['extras'=>'grid','buttons'=>'pair','thumbnails'=>'rail','limit'=>'8','radius'=>'8','sticky'=>'all','mobile'=>'price','background'=>'#ffffff'] + $base,
        'studio'=>['buttons'=>'fast','films'=>'before','reviews'=>'full','points'=>'2','sticky'=>'all','mobile'=>'photo','background'=>'#f1f3f5'] + $base,
        default=>$base,
    };
}

function defaults(): array {
    return [
        'default'=>'focus','lang'=>'da','categories'=>[], 'products'=>[], 'rules'=>array_keys(RECOMMENDATIONS),
        'frame_email'=>in_array(strtolower((string)wp_parse_url(home_url('/'),PHP_URL_HOST)),['azom.dk','www.azom.dk','staging.azom.dk','azomdk.staging.intelliserve.se'],true)?'info@azom.dk':'',
        'profiles'=>['focus'=>profile('focus'),'kit'=>profile('kit'),'studio'=>profile('studio')],
        'labels'=>['da'=>[],'nb'=>[]], 'paths'=>array_map(static fn($v)=>$v[1], PATHS),
    ];
}

function options(): array {
    $raw=get_option(OPTION, []);
    $result=(is_array($raw)?$raw:[]) + defaults();
    foreach (defaults()['profiles'] as $key=>$base) {
        $result['profiles'][$key]=($result['profiles'][$key]??[]) + $base;
    }
    return $result;
}

function revision(array $settings): string {
    return hash('sha256', serialize($settings));
}

function product_defaults(): array {
    return ['layout'=>'inherit', 'buttons'=>'inherit','source'=>'auto','picked'=>[], 'exclude'=>[],
        'video_mode'=>'auto','video_ids'=>[],'text'=>['da'=>[],'nb'=>[]]];
}

function resolve(array $settings, $product, string $force = ''): array {
    $id = $product->get_id();
    $individual = ($settings['products'][$id] ?? []) + product_defaults();
    $layout = $settings['default'];
    $origin = 'Butik';
    foreach ($settings['categories'] as $term=>$choice) {
        if (in_array((int)$term, $product->get_category_ids(), true)) {
            $layout = $choice;
            $origin = 'Kategori';
            break;
        }
    }
    if ($individual['layout'] !== 'inherit') {
        $origin = 'Produkt';
        $layout = $individual['layout'];
    }
    if (isset(LAYOUTS[$force])) {
        $layout = $force;
        $origin = 'Förhandsvisning';
    }
    $lang = $settings['lang'];
    $labels = [];
    foreach (COPY as $key=>$parts) $labels[$key] = $settings['labels'][$lang][$key] ?? $parts[$lang==='da'?1:2];
    $style=($settings['profiles'][$layout] ?? []) + profile($layout);
    if ($individual['buttons']!=='inherit') $style['buttons']=$individual['buttons'];
    return compact('layout','origin','individual','lang','labels','style') + [
        'paths'=>$settings['paths'], 'rules'=>$settings['rules'], 'frame_email'=>$settings['frame_email'],
        'products'=>$settings['products'],
    ];
}

function choice($value, array $choices, string $label): string {
    if (!is_string($value) || !isset($choices[$value])) throw new \InvalidArgumentException("Ogiltigt val för $label.");
    return $value;
}

function clean_text($value, int $max, string $label, bool $multi=false): string {
    if (!is_string($value) || !preg_match('/^.{0,'.$max.'}$/usD', str_replace("\r",'',$value))) {
        throw new \InvalidArgumentException("Kontrollera $label. Högst $max tecken.");
    }
    return $multi ? sanitize_textarea_field($value) : sanitize_text_field($value);
}

function chosen_ids($raw, int $main): array {
    if (!is_array($raw) || count($raw)>40) throw new \InvalidArgumentException('Välj högst 40 artiklar.');
    $ids = [];
    foreach ($raw as $value) {
        if (!is_scalar($value) || !ctype_digit((string)$value) || (int)$value<1 || (int)$value===$main) {
            throw new \InvalidArgumentException('Välj ett annat tillbehör än produkten själv.');
        }
        $ids[] = (int)$value;
    }
    return array_values(array_unique($ids));
}

function parse_videos($raw): array {
    if (!is_string($raw) || strlen($raw)>2500) throw new \InvalidArgumentException('Kontrollera filmlänkarna.');
    $ids = [];
    foreach (preg_split('/\s+/', trim($raw), -1, PREG_SPLIT_NO_EMPTY) as $line) {
        $id = $line;
        if (str_starts_with($line,'https://')) {
            $host = strtolower((string)wp_parse_url($line, PHP_URL_HOST));
            $path = (string)wp_parse_url($line,PHP_URL_PATH);
            if ($host === 'youtu.be') $id = trim($path,'/');
            if (in_array($host,['youtube.com','www.youtube.com','m.youtube.com','www.youtube-nocookie.com'],true)) {
                if ($path === '/watch') {
                    parse_str((string)wp_parse_url($line, PHP_URL_QUERY), $args);
                    $id = $args['v'] ?? '';
                } elseif (preg_match('~^/(?:embed|shorts)/([^/]+)/?$~D',$path,$m)) $id = $m[1];
            }
        }
        if (!is_string($id) || !preg_match('/^[a-zA-Z0-9_-]{11}$/D',$id)) {
            throw new \InvalidArgumentException('Ange ett YouTube-id eller en giltig YouTube-länk per rad.');
        }
        $ids[] = $id;
    }
    if (count($ids)>8) throw new \InvalidArgumentException('Välj högst åtta filmer.');
    return array_values(array_unique($ids));
}

// Both the unsaved preview and the save route take this exact path.
function parse_editor(array $form, array $before, int $id): array {
    if (($form['complete'] ?? '') !== 'yes') throw new \InvalidArgumentException('Ofullständigt formulär. Ladda om sidan.');
    $out = defaults();
    $out['default'] = choice($form['default']??null, LAYOUTS, 'butikens layout');
    $out['lang'] = choice($form['lang']??null, LANGS, 'kundspråk');
    $email=$form['frame_email']??'';
    if (!is_string($email) || strlen($email)>200 || ($email!=='' && !is_email($email))) {
        throw new \InvalidArgumentException('Kontrollera e-postadressen för ramval under Butikslänkar.');
    }
    if ($email!=='') $out['frame_email']=$email;
    $rules=$form['rules']??[];
    if (!is_array($rules)) throw new \InvalidArgumentException('Kontrollera valda tillbehör.');
    $out['rules']=array_values(array_intersect(array_keys(RECOMMENDATIONS),array_keys($rules)));
    $layouts = ['inherit'=>'Ärv'] + LAYOUTS;
    if (!is_array($form['categories']??[])) throw new \InvalidArgumentException('Kontrollera kategorierna.');
    foreach (($form['categories']??[]) as $term=>$value) {
        if (!is_int($term) || $term<=0) throw new \InvalidArgumentException('Ogiltig kategori.');
        if ($value!=='inherit') $out['categories'][$term] = choice($value, LAYOUTS, 'kategori');
    }
    foreach ($out['profiles'] as $key=>$base) {
        $raw = $form['profiles'][$key] ?? [];
        foreach (PROFILE_FIELDS as $k=>[$label,$choices]) {
            $out['profiles'][$key][$k] = choice($raw[$k]??null, $choices, $label);
        }
        foreach (TOGGLES as $k=>$_) $out['profiles'][$key][$k] = ($raw[$k]??'')==='1';
        foreach (['accent','background'] as $k) {
            $color = $raw[$k]??null;
            if (!is_string($color) || !preg_match('/^#[a-fA-F0-9]{6}$/D',$color)) throw new \InvalidArgumentException('Ogiltig färg.');
            $out['profiles'][$key][$k] = $color;
        }
    }
    foreach (PATHS as $k=>[$label,$default]) {
        $path = $form['paths'][$k]??null;
        if (!is_string($path) || strlen($path)>320 || ($path!=='' && !preg_match('~^/(?!/)[\pL\pN/_.-]*$~uD',$path))) {
            throw new \InvalidArgumentException("Ange en lokal sökväg för $label, exempelvis /contact/.");
        }
        $out['paths'][$k] = $path!=='' ? $path : $default;
    }
    $out['products']=$before['products'];
    $item = product_defaults();
    $row = $form['item']??[];
    $item['layout']=choice($row['layout']??null,$layouts,'produktlayout');
    $item['buttons']=choice($row['buttons']??null,['inherit'=>'Ärv']+BUTTONS,'produktens köpknappar');
    $item['source']=choice($row['source']??null,['auto'=>1,'manual'=>1,'off'=>1],'tillbehör');
    $item['video_mode']=choice($row['video_mode']??null,['auto'=>1,'replace'=>1,'off'=>1],'filmer');
    $item['video_ids']=parse_videos($row['videos']??'');
    foreach (['picked','exclude'] as $k) $item[$k]=chosen_ids($row[$k]??[], $id);
    if (array_intersect($item['picked'],$item['exclude'])) throw new \InvalidArgumentException('Samma artikel kan inte väljas och döljas samtidigt.');
    foreach (LANGS as $lang=>$_) {
        foreach (COPY as $key=>$parts) {
            $max = in_array($key,LONG_LABELS,true)?350:70;
            $value = clean_text($form['labels'][$lang][$key]??null,$max,$parts[0]);
            if ($value!=='' && $value!==$parts[$lang==='da'?1:2]) $out['labels'][$lang][$key]=$value;
        }
        foreach (PRODUCT_TEXT as $k=>[$label,$max]) {
            $value=clean_text($row['text'][$lang][$k]??null,$max,$label,!in_array($k,['title','subtitle','extra_title','extra_line'],true));
            if (in_array($k,['extra_line','extra_info'],true) && guaranteed($value)) {
                throw new \InvalidArgumentException('Ta bort garantiuppgifter från tillbehörstexten på '.LANGS[$lang].'.');
            }
            if ($value!=='') $item['text'][$lang][$k]=$value;
        }
        if (isset($item['text'][$lang]['extra_title'])!==isset($item['text'][$lang]['extra_body'])) {
            throw new \InvalidArgumentException('Ange både rubrik och text i det extra avsnittet på '.LANGS[$lang].'.');
        }
    }
    if ($item===product_defaults()) unset($out['products'][$id]);
    else $out['products'][$id]=$item;
    return $out;
}
