<?php
namespace Azom\Cart;
defined('ABSPATH') || exit;

add_action('admin_menu',static function () {
    $id=add_menu_page('Azom – Varukorg','Varukorg','manage_options',SLUG,__NAMESPACE__.'\\admin_page','dashicons-cart',59);
    add_action('load-'.$id,__NAMESPACE__.'\\save');
    add_action('admin_enqueue_scripts',static function ($hook) use($id) {
        if ($hook!==$id) return;
        wp_enqueue_style('azom-cart-admin',asset('admin.css'),[],VERSION);
        wp_enqueue_script('azom-cart-admin',asset('admin.js'),[],VERSION,true);
    });
});
add_filter('plugin_action_links_'.plugin_basename(FILE),static function ($links) {
    array_unshift($links,'<a href="'.esc_url(admin_url('admin.php?page='.SLUG)).'">Inställningar</a>');
    return $links;
});

function version_key(): string {
    return wp_hash(serialize(settings()));
}

function reject(string $message): void {
    wp_die(esc_html($message),'Inställningarna sparades inte',['response'=>409,'back_link'=>true]);
}

function read_form(array $input): array {
    foreach (array_merge(array_keys(choices()),['radius','color']) as $field) {
        if (!is_string($input[$field]??null)) reject('Ofullständigt formulär. Ladda om sidan innan du sparar.');
    }
    foreach (choices() as $key=>$parts) {
        if (!array_key_exists($input[$key],$parts[1])) reject('Ett val är ogiltigt. Välj ett alternativ i listan.');
    }
    if (!preg_match('/^#[a-f0-9]{6}$/iD',$input['color']) || !ctype_digit($input['radius']) || (int)$input['radius']>26) reject('Kontrollera knappfärgen och hörnradien.');
    foreach (destinations() as $key=>$_) {
        if (!is_string($input['pages'][$key]??null) || !ctype_digit($input['pages'][$key])) reject('Kontrollera sidlänkarna.');
        $id=(int)$input['pages'][$key];
        if ($id && (get_post_type($id)!=='page' || get_post_status($id)!=='publish' || get_post_field('post_password',$id)
            || in_array($id,[wc_get_page_id('cart'),wc_get_page_id('checkout')],true))) reject('Välj en publicerad, öppen informationssida.');
    }
    foreach (['da','nb'] as $lang) foreach (copybook() as $key=>$_) {
        if (!is_string($input['texts'][$lang][$key]??null)) reject('Alla texter kom inte fram. Dina tidigare inställningar finns kvar.');
    }
    $pairs=[];
    $rows=$input['relations']??null;
    if (!is_array($rows) || !count($rows)) reject('Listan med tillbehör saknas. Ladda om sidan.');
    foreach ($rows as $row) {
        if (!is_array($row) || !is_string($row['from']??null) || !is_string($row['to']??null)) reject('Kontrollera tillbehören.');
        if (!empty($row['omit']) || (trim($row['from'])==='' && trim($row['to'])==='')) continue;
        $pair=[];
        foreach (['from','to'] as $key) {
            if (!preg_match('/^(\d+)(?:\s+·\s+.*)?$/uD',trim($row[$key]),$m) || get_post_type((int)$m[1])!=='product'
                || get_post_status((int)$m[1])!=='publish') reject('Välj en publicerad huvudprodukt och ett publicerat tillbehör för varje koppling. Markera Ta bort för inaktuella produkter.');
            $pair[]=(int)$m[1];
        }
        if ($pair[0]===$pair[1]) reject('En produkt kan inte rekommendera sig själv.');
        if (!in_array($pair,$pairs,true)) $pairs[]=$pair;
    }
    if (count($pairs)>40) reject('Du kan ange upp till 40 egna kopplingar. Fler kan läggas till via korsförsäljning i WooCommerce.');
    $input['pairs']=$pairs;
    return clean($input);
}

function save(): void {
    if (($_SERVER['REQUEST_METHOD']??'')!=='POST') return;
    if (!current_user_can('manage_options')) reject('Du saknar behörighet.');
    check_admin_referer('azc-settings');
    if (!is_string($_POST['azc_version']??null) || !hash_equals(version_key(),$_POST['azc_version'])) reject('Någon har redan ändrat inställningarna. Ladda om sidan för att se den senaste versionen.');
    if (empty($_POST['azc_complete']) || !is_array($_POST['azc']??null)) reject('Alla uppgifter kom inte fram. Ladda om sidan.');
    $reset=($_POST['azc_reset']??'')==='1';
    if ($reset && empty($_POST['azc_confirm'])) reject('Bekräfta återställningen genom att markera rutan.');
    $next=$reset?defaults():read_form(wp_unslash($_POST['azc']));
    update_option(OPTION,$next,false);
    if ($next!==settings()) reject('Kunde inte spara inställningarna. Läs in sidan på nytt.');
    wp_safe_redirect(admin_url('admin.php?page='.SLUG.'&saved='.($reset?'reset':'yes')),303);
    exit;
}
function toggle(array $s,string $key): void {
    ?><label class="ac-check"><input type="checkbox" name="azc[<?= esc_attr($key) ?>]" value="1" <?php checked($s[$key]); ?>><?= esc_html(switches()[$key][0]) ?></label><?php
}
function choice(array $s,string $key): void {
    [$name,$list]=choices()[$key];
    ?>
    <label class="ac-field"><?= esc_html($name) ?>
        <select name="azc[<?= esc_attr($key) ?>]"><?php foreach ($list as $val=>$label): ?>
            <option value="<?= esc_attr($val) ?>" <?php selected($s[$key],(string)$val); ?>><?= esc_html($label) ?></option>
        <?php endforeach; ?></select>
    </label>
    <?php
}
function relation($index,array $pair,array $list): void {
    ?><div class="ac-row">
        <?php foreach (['from'=>'Produkt i korgen','to'=>'Visa detta tillbehör'] as $key=>$title):
            $id=$pair[$key==='from'?0:1]??0; ?>
            <label class="ac-field"><?= esc_html($title) ?>
                <input type="text" list="ac-products" autocomplete="off" placeholder="Sök på namn eller ID…"
                    name="azc[relations][<?= esc_attr($index) ?>][<?= esc_attr($key) ?>]" value="<?= esc_attr($list[$id]??($id?:'')) ?>">
            </label>
        <?php endforeach; ?>
        <label class="ac-check"><input type="checkbox" name="azc[relations][<?= esc_attr($index) ?>][omit]" value="1">Ta bort</label>
    </div><?php
}
function admin_page(): void {
    if (!current_user_can('manage_options')) reject('Du saknar behörighet.');
    if (!function_exists('WC')) {echo '<div class="wrap"><h1>Varukorg</h1><p>Aktivera WooCommerce först.</p></div>';return;}
    $s=settings();
    $pages=get_pages(['post_status'=>'publish','sort_column'=>'post_title','exclude'=>[wc_get_page_id('cart'),wc_get_page_id('checkout')]]);
    $products=get_posts(['post_type'=>'product','post_status'=>'publish','numberposts'=>600,'orderby'=>'title','order'=>'ASC',
        'update_post_meta_cache'=>false,'update_post_term_cache'=>false]);
    $list=[];
    foreach ($products as $product) {
        if (!$product->post_password) $list[$product->ID]=$product->ID.' · '.wp_strip_all_tags($product->post_title);
    }
    $shipping=wc_shipping_enabled() && wc_get_shipping_method_count(true)>0;
    $tax=wc_tax_enabled();
    $coupons=wc_coupons_enabled();
    $langs=['da'=>'Danska','nb'=>'Norska (bokmål)'];
    ?>
    <div class="wrap" id="azc-admin">
        <h1>Varukorg</h1>
        <?php if (isset($_GET['saved'])): ?><div class="notice notice-success is-dismissible"><p><?= $_GET['saved']==='reset'?'Grundinställningarna är återställda.':'Varukorgen är uppdaterad.' ?></p></div><?php endif; ?>
        <p>Styr kundens varukorgssida. Sidopanelen har egna inställningar under <a href="<?= esc_url(admin_url('admin.php?page=azom-minicart')) ?>">Minikorg</a>.</p>
        <form method="post">
            <button type="submit" hidden>Spara ändringar</button>
            <?php wp_nonce_field('azc-settings'); ?>
            <input type="hidden" name="azc_version" value="<?= esc_attr(version_key()) ?>">
            <div class="ac-toolbar">
                <nav aria-label="Inställningar för varukorgen">
                    <?php foreach (['grund'=>'Översikt','design'=>'Utseende','kop'=>'Köp','lankar'=>'Länkar','extra'=>'Tillbehör','texter'=>'Texter','preview'=>'Förhandsvisa'] as $id=>$title): ?>
                        <a href="#ac-<?= $id ?>"><?= $title ?></a>
                    <?php endforeach; ?>
                </nav>
                <div class="ac-actions">
                    <span id="ac-dirty" role="status"></span>
                    <button class="button" type="button" id="ac-revert" hidden>Ångra ändringar</button>
                    <button class="button button-primary">Spara ändringar</button>
                </div>
            </div>
            <div class="ac-grid">
                <div>
                    <section id="ac-grund">
                        <h2>Grundinställningar</h2>
                        <?php toggle($s,'enabled'); ?>
                        <div class="ac-pair"><?php choice($s,'language');choice($s,'layout'); ?></div>
                        <p>Om du stänger av tilläggets visning får kunden tillbaka temats tidigare varukorg. Innehållet i korgen påverkas inte.</p>
                    </section>
                    <section id="ac-design">
                        <h2>Utseende</h2>
                        <div class="ac-pair">
                            <?php choice($s,'button'); ?>
                            <label class="ac-field">Egen knappfärg<input type="color" name="azc[color]" value="<?= esc_attr($s['color']) ?>"></label>
                            <label class="ac-field">Hörnradie i pixlar (0–26)<input type="number" min="0" max="26" name="azc[radius]" value="<?= (int)$s['radius'] ?>" required></label>
                        </div>
                        <?php foreach (['steps','photos','links','sku','unit','back'] as $key) toggle($s,$key); ?>
                    </section>
                    <section id="ac-kop">
                        <h2>Antal och betalning</h2>
                        <?php foreach (['auto','undo','mobile','sticky','codes','tax'] as $key) toggle($s,$key); ?>
                        <?php choice($s,'coupon'); ?>
                        <p>WooCommerce räknar ut priser, avgifter, frakt och moms. Lagerregler och kundens möjlighet att ta bort varor gäller alltid.</p>
                        <?php if (!$shipping): ?><p class="ac-info">Inga aktiva fraktmetoder hittades. För fysiska produkter visas en länk till leveransvillkoren när den finns. Kontrollera <a href="<?= esc_url(admin_url('admin.php?page=wc-settings&tab=shipping')) ?>">WooCommerce → Frakt</a>.</p><?php endif; ?>
                        <?php if (!$tax): ?><p class="ac-info">Momsberäkning är avstängd i WooCommerce. Ingen momsrad visas.</p><?php endif; ?>
                        <?php if (!$coupons): ?><p class="ac-info">Rabattkoder är avstängda i WooCommerce.</p><?php endif; ?>
                    </section>
                    <section id="ac-lankar">
                        <h2>Hjälp och länkar</h2>
                        <?php foreach (['help','emptyHelp','policies'] as $key) toggle($s,$key); ?>
                        <div class="ac-pair">
                        <?php foreach (destinations() as $key=>[$title,$slug]): ?>
                            <label class="ac-field"><?= esc_html($title) ?>
                                <select name="azc[pages][<?= esc_attr($key) ?>]">
                                    <option value="0">Automatiskt (<?= esc_html($slug) ?>)</option>
                                    <?php foreach ($pages as $page): if ($page->post_password) continue; ?>
                                    <option value="<?= (int)$page->ID ?>" <?php selected($s['pages'][$key],$page->ID); ?>><?= esc_html($page->post_title) ?></option>
                                    <?php endforeach; ?>
                                </select>
                            </label>
                        <?php endforeach; ?>
                        </div>
                        <p>Om en vald sida blir privat eller tas bort används en publicerad standardsida när den finns. Knappar utan en säker destination döljs.</p>
                    </section>
                    <section id="ac-extra">
                        <h2>Tillbehör och korsförsäljning</h2>
                        <?php toggle($s,'extras');choice($s,'limit'); ?>
                        <p>Välj endast tillbehör som passar produkten. Dina egna kopplingar visas först, sedan korsförsäljning från WooCommerce. Varor som redan ligger i korgen eller saknas i lager filtreras bort. Om det inte finns några förslag döljs hela sektionen.</p>
                        <datalist id="ac-products"><?php foreach ($list as $text): ?><option value="<?= esc_attr($text) ?>"></option><?php endforeach; ?></datalist>
                        <div id="ac-rows"><?php foreach (array_merge($s['pairs'],[[]]) as $index=>$pair) relation($index,$pair,$list); ?></div>
                        <button class="button" type="button" id="ac-add" <?= count($s['pairs'])>=40?'disabled':'' ?>>Lägg till koppling</button>
                        <p><span id="ac-pair-count"><?= count($s['pairs']) ?></span> av 40 egna kopplingar. Sök på namn eller skriv ett produkt-ID.</p>
                        <p id="ac-pair-error" role="alert" hidden></p>
                    </section>
                    <section id="ac-texter">
                        <h2>Kundtexter</h2>
                        <div hidden id="ac-search">
                            <label class="ac-field">Sök bland kundtexterna
                                <input type="search" id="ac-filter" placeholder="Sök på svenska, danska eller norska">
                            </label>
                            <span id="ac-hits" role="status"></span>
                        </div>
                        <p>Språken sparas separat. Välj kundspråk högst upp. Ett tomt fält ger standardtexten. Produktdata och WooCommerces egna meddelanden följer butiksspråket.</p>
                        <?php foreach ($langs as $lang=>$name): ?>
                            <details class="ac-words" data-lang="<?= esc_attr($lang) ?>" <?= $s['language']===$lang?'open':'' ?>>
                                <summary><?= esc_html($name) ?></summary>
                                <div class="ac-pair">
                                <?php foreach (copybook() as $key=>$row): ?>
                                    <label class="ac-field<?= text_limit($key)>72?' ac-wide':'' ?>"><?= esc_html($row[0]) ?>
                                        <input type="text" lang="<?= esc_attr($lang) ?>" maxlength="<?= (int)text_limit($key) ?>"
                                            name="azc[texts][<?= esc_attr($lang) ?>][<?= esc_attr($key) ?>]" value="<?= esc_attr($s['texts'][$lang][$key]??'') ?>"
                                            placeholder="<?= esc_attr($row[$lang==='nb'?2:1]) ?>">
                                    </label>
                                <?php endforeach; ?>
                                </div>
                            </details>
                        <?php endforeach; ?>
                    </section>
                    <section>
                        <details><summary>Återställ till standard</summary>
                            <p>Detta återställer även texterna och dina egna tillbehörskopplingar. Varukorgar och produktdata i WooCommerce påverkas inte.</p>
                            <label class="ac-check"><input type="checkbox" name="azc_confirm" value="1">Jag vill återställa alla inställningar</label>
                            <button type="submit" name="azc_reset" value="1" class="button" formnovalidate>Återställ varukorgen</button>
                        </details>
                    </section>
                    <input type="hidden" name="azc_complete" value="1">
                    <button class="button button-primary button-large">Spara ändringar</button>
                </div>
                <aside id="ac-preview">
                    <section>
                        <div class="ac-line"><h2>Förhandsvisning</h2><span id="ac-state"></span></div>
                        <label class="ac-check"><input type="checkbox" id="ac-empty">Visa tom varukorg</label>
                        <div id="ac-demo" data-coupon="<?= (int)$coupons ?>" data-shipping="<?= (int)$shipping ?>">
                            <strong data-text="heading"></strong>
                            <div data-full>
                                <div class="ac-steps" data-show="steps"><span data-text="cart"></span> → <span data-text="pay"></span> → <span data-text="done"></span></div>
                                <div class="ac-card ac-line"><span class="dashicons dashicons-car" data-show="photos"></span>
                                    <div><b>AZOM DLR</b><div data-show="sku"><span data-text="sku"></span> 103017</div>
                                        <div data-show="unit">3.569 kr. <span data-text="unit"></span></div>
                                        − &nbsp; 1 &nbsp; + <span id="ac-manual" data-text="update"></span>
                                    </div>
                                    <b>3.569 kr.</b>
                                </div>
                                <div class="ac-card">
                                    <strong data-text="summary"></strong>
                                    <div class="ac-line"><span data-text="subtotal"></span> 3.569 kr.</div>
                                    <div class="ac-line"><span data-text="shipping"></span><span data-text="<?= $shipping?'pending':'terms' ?>"></span></div>
                                    <div data-show="codes" data-text="coupon"></div>
                                    <div id="ac-demo-code"><span data-text="code"></span> · <b data-text="apply"></b></div>
                                    <div class="ac-line"><b data-text="estimated"></b><b>3.569 kr.</b></div>
                                    <div class="ac-button" data-text="checkout"></div>
                                    <div data-text="note"></div>
                                </div>
                                <div data-show="back" data-text="continue"></div>
                                <div data-show="help"><b data-text="help"></b> <div data-text="hint"></div><span data-text="contact"></span></div>
                            </div>
                            <div data-empty hidden class="ac-card"><strong data-text="empty"></strong><p data-text="intro"></p>
                                <div class="ac-button" data-text="shop"></div>
                                <span data-show="emptyHelp" data-text="contact"></span>
                            </div>
                        </div>
                        <p>Exempel med en fiktiv vara. Besökarna ser ändringarna när du sparar.</p>
                        <a href="<?= esc_url(wc_get_cart_url()) ?>" target="_blank" rel="noopener">Öppna varukorgen i en ny flik ↗</a>
                    </section>
                </aside>
            </div>
        </form>
    </div>
    <?php
}
