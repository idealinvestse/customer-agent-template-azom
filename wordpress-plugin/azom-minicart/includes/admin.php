<?php
namespace Azom\MiniCart;
defined('ABSPATH') || exit;

add_action('admin_menu', static function () {
    $id = add_menu_page('Azom – Minikorg', 'Minikorg', 'manage_options', 'azom-minicart',
        __NAMESPACE__ . '\\admin_page', 'dashicons-cart', 58);
    add_action('load-' . $id, __NAMESPACE__ . '\\save');
    add_action('admin_enqueue_scripts', static function ($hook) use ($id) {
        if ($hook !== $id) return;
        wp_enqueue_style('azmc-admin',asset('admin.css'),[],VERSION);
        wp_enqueue_script('azmc-admin',asset('admin.js'),[],VERSION,true);
    });
});

function revision(): string {
    return wp_hash(serialize(settings()));
}

function save(): void {
    if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST') return;
    if (!current_user_can('manage_options')) wp_die('Du saknar behörighet.');
    check_admin_referer('azmc-save');
    if (!is_string($_POST['revision'] ?? null) || !hash_equals(revision(), $_POST['revision'])) {
        wp_die('Inställningarna har ändrats i en annan flik. Ladda om sidan innan du sparar igen.',
            'Nyare inställningar finns', ['response'=>409,'back_link'=>true]);
    }
    $input = $_POST['azmc'] ?? null;
    $reset = ($_POST['do_reset'] ?? '') === '1';
    if (empty($_POST['complete']) || !is_array($input)) {
        wp_die('Formuläret är ofullständigt. Dina inställningar är oförändrade.');
    }
    if ($reset && empty($_POST['confirm_reset'])) wp_die('Markera rutan för att bekräfta återställningen.');
    if (!$reset && !complete_form($input)) {
        wp_die('Alla fält kom inte fram. Ladda om sidan innan du sparar. Dina inställningar är oförändrade.');
    }
    $next = $reset ? defaults() : clean(wp_unslash($input));
    update_option(OPTION,$next,false);
    if (settings() != $next) wp_die('Inställningarna kunde inte sparas. Kontrollera värdena och försök igen.');
    wp_safe_redirect(admin_url('admin.php?page=azom-minicart&saved='.($reset?'reset':'yes')));
    exit;
}

// Unchecked boxes are omitted by the browser. Text fields are always posted, even when empty.
function complete_form(array $input): bool {
    foreach (['lang','position','style','side','color','width'] as $name) {
        if (!is_string($input[$name] ?? null)) return false;
    }
    foreach (['da','nb'] as $lang) {
        foreach (phrases() as $name=>$row) {
            if ($row[0] && !is_string($input['texts'][$lang][$name] ?? null)) return false;
        }
    }
    return true;
}

function select(string $key,string $label,array $values,array $s): void {
    ?>
    <label class="mc-field"><?= esc_html($label) ?>
    <select name="azmc[<?= esc_attr($key) ?>]">
    <?php foreach ($values as $keyValue=>$value): ?>
        <option value="<?= esc_attr($keyValue) ?>" <?php selected($keyValue,$s[$key]); ?>><?= esc_html($value) ?></option>
    <?php endforeach; ?>
    </select></label>
    <?php
}

function toggle(string $key,array $s): void {
    ?><label class="mc-check"><input type="checkbox" name="azmc[<?= esc_attr($key) ?>]" value="1" <?php checked($s[$key]); ?>><?= esc_html(toggles()[$key][0]) ?></label><?php
}

function admin_page(): void {
    if (!current_user_can('manage_options')) wp_die('Du saknar behörighet.');
    $s=settings();
    $names=['da'=>'Danska','nb'=>'Norska (bokmål)'];
    $tax = function_exists('wc_tax_enabled') && wc_tax_enabled();
    $taxExtra = $tax && get_option('woocommerce_tax_display_cart') === 'excl';
    $coupons = function_exists('wc_coupons_enabled') && wc_coupons_enabled();
    ?>
    <div class="wrap" id="azmc-admin">
        <h1>Minikorg</h1>
        <?php if (isset($_GET['saved'])): ?>
        <div class="notice notice-success is-dismissible"><p><?= $_GET['saved']==='reset' ? 'Grundinställningarna har återställts.' : 'Inställningarna har sparats.' ?></p></div>
        <?php endif; ?>
        <p>Styr varukorgen på hela webbplatsen. Kundernas produkter och priser hämtas från WooCommerce.</p>
        <form method="post">
            <button type="submit" hidden>Spara inställningar</button>
            <?php wp_nonce_field('azmc-save'); ?>
            <input type="hidden" name="revision" value="<?= esc_attr(revision()) ?>">
            <div class="mc-layout">
                <div>
                    <section>
                        <h2>Visning och beteende</h2>
                        <?php toggle('enabled',$s); toggle('auto',$s); toggle('zero',$s); ?>
                        <div class="mc-pair">
                            <?php
                            select('lang','Kundspråk',$names,$s);
                            select('position','Varukorgsknapp',['header'=>'I sidhuvudet','floating'=>'Flytande nere till höger'],$s);
                            select('side','Öppna panelen från',['right'=>'Höger','left'=>'Vänster'],$s);
                            select('style','Utseende',['standard'=>'Standard','compact'=>'Kompakt'],$s);
                            ?>
                            <label class="mc-field">Bredd på dator (350–600 px)
                                <input type="number" min="350" max="600" required name="azmc[width]" value="<?= (int)$s['width'] ?>">
                            </label>
                            <label class="mc-field">Färg på primärknappen
                                <input type="color" name="azmc[color]" value="<?= esc_attr($s['color']) ?>">
                            </label>
                        </div>
                        <p>På sidor utan huvudmeny visas en flytande knapp. Stänger du av minikorgen återgår butiken till sina tidigare varukorgar.</p>
                    </section>
                    <section>
                        <h2>Varor och tillval</h2>
                        <?php foreach (['photos','products','quantity','remove','recommend'] as $key) toggle($key,$s); ?>
                        <p>Produktförslag hämtas från korsförsäljning i WooCommerce. Kunden väljer eventuella tillval på produktsidan.</p>
                    </section>
                    <section>
                        <h2>Summering och kassa</h2>
                        <?php foreach (['coupon','shipping','tax','cartLink','continue'] as $key) toggle($key,$s); ?>
                        <?php if (!$tax): ?>
                            <p><strong>Momsberäkning är avstängd i WooCommerce.</strong> Minikorgen visar en momsrad först när WooCommerce räknar ut ett momsbelopp.</p>
                        <?php elseif ($taxExtra): ?>
                            <p>WooCommerce visar priser exklusive moms. Tillkommande moms visas därför alltid före totalsumman.</p>
                        <?php endif; ?>
                        <p>Ändring av antal och rabattkoder sker i den ordinarie varukorgen när kunden redan är i kassan. Länken till hela korgen finns alltid om redigeringen har begränsats.</p>
                        <?php if (!$coupons): ?>
                            <p><strong>Rabattkoder är avstängda i WooCommerce.</strong></p>
                        <?php endif; ?>
                    </section>
                    <section>
                        <h2>Kundtexter</h2>
                        <p>Välj vilket språk du vill redigera. Vilken version besökarna ser styrs av Kundspråk ovan. Tomma fält använder den förvalda texten.</p>
                        <?php foreach ($names as $lang=>$name): ?>
                        <details <?= $lang===$s['lang']?'open':'' ?>>
                            <summary><?= esc_html($name) ?></summary>
                            <?php foreach (phrases() as $key=>$row): if (!$row[0]) continue; ?>
                            <label class="mc-field"><?= esc_html($row[0]) ?>
                            <input type="text" lang="<?= esc_attr($lang) ?>" name="azmc[texts][<?= esc_attr($lang) ?>][<?= esc_attr($key) ?>]"
                                maxlength="<?= in_array($key,['intro','note'],true)?250:70 ?>"
                                placeholder="<?= esc_attr($row[$lang==='nb'?2:1]) ?>" value="<?= esc_attr($s['texts'][$lang][$key] ?? '') ?>">
                            </label>
                            <?php endforeach; ?>
                        </details>
                        <?php endforeach; ?>
                    </section>
                    <section>
                        <details><summary>Återställ inställningar</summary>
                            <p>Detta återställer även kundtexterna på båda språken. Produkterna och kundernas varukorgar påverkas inte.</p>
                            <label class="mc-check"><input type="checkbox" name="confirm_reset" value="1">Jag vill återställa minikorgen</label>
                            <button type="submit" class="button" name="do_reset" value="1" formnovalidate>Återställ till standard</button>
                        </details>
                    </section>
                    <input type="hidden" name="complete" value="1">
                    <button class="button button-primary button-large">Spara inställningar</button>
                </div>
                <aside>
                    <section>
                        <div class="mc-bar"><h2>Förhandsvisning</h2><span id="azmc-state"><?= $s['enabled']?'Aktiv':'Avstängd' ?></span></div>
                        <div class="mc-bar">
                            <label class="mc-check"><input type="checkbox" id="azmc-demo-empty">Visa tom korg</label>
                            <span id="azmc-lang"></span>
                        </div>
                        <div class="mc-demo" data-tax="<?= !$tax ? 'off' : ($taxExtra ? 'extra' : 'included') ?>" data-coupons="<?= $coupons ? 'on' : 'off' ?>">
                            <div class="mc-title"><span class="dashicons dashicons-cart"></span><strong data-label="title"></strong><span>×</span></div>
                            <div data-filled>
                                <div class="mc-product"><span data-choice="photos" class="dashicons dashicons-car"></span><div><strong>AZOM MX4</strong><br>
                                <span data-choice="quantity">− &nbsp; 1 &nbsp; +</span>
                                <span data-choice="remove" data-label="remove"></span></div><b><?= $taxExtra ? '1.999,20' : '2.499' ?> kr.</b></div>
                                <div data-choice="coupon" data-label="coupon"></div>
                                <div data-choice="recommend" data-label="related"></div>
                                <div data-choice="shipping" data-label="delivery"></div>
                                <?php if ($taxExtra): ?><div><span data-label="vat"></span> 499,80 kr.</div><?php endif; ?>
                                <div class="mc-total"><span data-label="total"></span> <b>2.499 kr.</b></div>
                                <div data-choice="tax" hidden><span data-label="tax"></span> 499,80 kr.</div>
                                <div class="mc-cta" data-label="pay"></div>
                                <div data-choice="cartLink" data-label="view"></div>
                                <div data-choice="continue" data-label="more"></div>
                                <div data-label="note"></div>
                            </div>
                            <div data-empty hidden>
                                <span class="dashicons dashicons-cart"></span>
                                <strong data-label="empty"></strong><p data-label="intro"></p>
                                <div class="mc-cta" data-label="shop"></div>
                            </div>
                        </div>
                        <p>Exempel med fiktiva varor. Spara för att visa ändringarna i butiken.</p>
                        <button class="button button-primary button-large">Spara inställningar</button>
                        <p id="azmc-unsaved" role="status"></p>
                    </section>
                </aside>
            </div>
        </form>
        <script type="application/json" id="azmc-defaults"><?= wp_json_encode(phrases(), JSON_HEX_TAG|JSON_HEX_AMP|JSON_HEX_APOS|JSON_HEX_QUOT) ?></script>
    </div>
    <?php
}
