<?php
namespace AzomDK\Tak;
defined('ABSPATH') || exit;

const CAPABILITY = 'manage_woocommerce';
const SLUG = 'azom-tak';

add_action('admin_menu', static function () {
    $screen = add_menu_page('Tacksida', 'Tacksida', CAPABILITY, SLUG, __NAMESPACE__.'\editor', 'dashicons-yes-alt', 59.5);
    add_action('admin_enqueue_scripts', static function ($hook) use ($screen) {
        if ($hook !== $screen) return;
        if (current_user_can('upload_files')) wp_enqueue_media();
        wp_enqueue_style(SLUG, plugins_url('admin.css', __FILE__), [], VERSION);
        wp_enqueue_script(SLUG, plugins_url('admin.js', __FILE__), [], VERSION, true);
    });
}, 60);

add_filter('plugin_action_links_'.plugin_basename(__DIR__.'/azom-tak.php'), static function ($links) {
    if (current_user_can(CAPABILITY)) {
        array_unshift($links, '<a href="'.esc_url(admin_url('admin.php?page='.SLUG)).'">Redigera tacksidan</a>');
    }
    return $links;
});

function revision(array $options): string {
    return hash('sha256', serialize($options));
}

function submission(): array {
    if (!current_user_can(CAPABILITY)) wp_die('Du saknar behörighet att ändra tacksidan.', '', ['response'=>403]);
    check_admin_referer(SLUG);
    return parse_settings(wp_unslash($_POST));
}

add_action('admin_post_azom_tak_save', static function () {
    try {
        $options = submission();
    } catch (\InvalidArgumentException $error) {
        wp_die(esc_html($error->getMessage()), 'Kunde inte spara', ['back_link'=>true, 'response'=>400]);
    }
    $previous = settings();
    $posted_rev = $_POST['revision'] ?? '';
    if (!is_string($posted_rev) || !hash_equals(revision($previous), $posted_rev)) {
        wp_die('Inställningarna har ändrats i ett annat fönster. Ladda om sidan innan du sparar.', 'Ändringarna sparades inte', ['response'=>409]);
    }
    if ($options !== $previous && !update_option(OPTION, $options, false)) {
        wp_die('Det gick inte att spara. Försök igen.', 'Databasfel', ['back_link'=>true]);
    }
    wp_safe_redirect(admin_url('admin.php?page='.SLUG.'&saved=1'));
    exit;
});

add_action('wp_ajax_azom_tak_preview', static function () {
    try {
        $options = submission();
    } catch (\InvalidArgumentException $error) {
        wp_send_json_error($error->getMessage(), 400);
    }
    $state = $_POST['sample'] ?? '';
    $lang = $_POST['editing'] ?? '';
    if (!is_string($state) || !isset(STATES[$state]) || !is_string($lang) || !isset(LANGUAGES[$lang])) {
        wp_send_json_error('Välj språk och orderstatus.', 400);
    }
    $options['language'] = $lang;
    require_once __DIR__.'/preview.php';
    wp_send_json_success(preview($options, $state, ($_POST['kind'] ?? '') === 'physical'));
});

function choices(array $values, string $selected): void {
    foreach ($values as $key=>$name) {
        echo '<option value="'.esc_attr($key).'" '.selected($selected, $key, false).'>'.esc_html($name).'</option>';
    }
}

function sort_list(string $group, array $keys, array $labels): void {
    ?>
    <ol class="azt-sort" id="azt-<?php echo esc_attr($group); ?>">
    <?php foreach ($keys as $key): ?>
        <li><input type="hidden" name="<?php echo esc_attr($group); ?>[]" value="<?php echo esc_attr($key); ?>">
            <span><?php echo esc_html($labels[$key]); ?></span>
            <?php foreach (['up'=>'upp','down'=>'ned'] as $dir=>$word): ?>
                <button type="button" class="button" data-move="<?php echo esc_attr($dir); ?>" aria-label="<?php echo esc_attr('Flytta '.$labels[$key].' '.$word); ?>"><?php echo $dir==='up'?'↑':'↓'; ?></button>
            <?php endforeach; ?>
        </li>
    <?php endforeach; ?>
    </ol>
    <?php
}

function editor(): void {
    if (!current_user_can(CAPABILITY)) wp_die('Du saknar behörighet.');
    $options = settings();
    $language = $options['language'];
    $groups = fields();
    ?>
    <div class="wrap azt-admin">
        <h1>Tacksida</h1>
        <?php if (isset($_GET['saved'])): ?><div class="notice notice-success is-dismissible"><p>Inställningarna har sparats.</p></div><?php endif; ?>
        <p>Anpassa sidan som visas efter köpet. Orderuppgifter, betalningslänk och åtkomst styrs alltid av WooCommerce.</p>
        <form id="azt-editor" method="post" action="<?php echo esc_url(admin_url('admin-post.php')); ?>">
            <input type="hidden" name="action" value="azom_tak_save">
            <input type="hidden" name="revision" value="<?php echo esc_attr(revision($options)); ?>">
            <?php wp_nonce_field(SLUG); ?>
            <div class="azt-tools">
                <label>Kundens språk <select name="language"><?php choices(LANGUAGES, $language); ?></select></label>
                <label>Redigera och visa <select name="editing"><?php choices(LANGUAGES, $language); ?></select></label>
                <span id="azt-dirty" role="status"></span>
                <button class="button button-primary button-large">Spara ändringar</button>
            </div>
            <?php foreach (LOCALES as $lang=>$locale):
                if (get_locale() !== $locale && !in_array($locale, get_available_languages(), true)): ?>
                <p class="azt-warning">Installera språkpaketet för <?php echo esc_html(LANGUAGES[$lang]); ?> (<?php echo esc_html($locale); ?>) i WordPress och WooCommerce för att även få systemmeddelanden på det språket.</p>
            <?php endif; endforeach; ?>
            <div class="azt-columns">
                <div class="azt-controls">
                    <p>Layout och synlighet gäller båda språken. Texter och länkar sparas separat. Lämna ett fält tomt för standardvärdet.</p>
                    <details open><summary>Utseende och ordning</summary>
                        <label>Placering av kort <select name="layout"><?php choices(['right'=>'Till höger','left'=>'Till vänster','single'=>'Under orderdetaljerna'], $options['layout']); ?></select></label>
                        <div class="azt-colors">
                        <?php foreach (['accent'=>'Knappar', 'hero'=>'Rubrikfält', 'background'=>'Bakgrund'] as $key=>$label): ?>
                            <label><?php echo esc_html($label); ?><input type="color" name="<?php echo esc_attr($key); ?>" value="<?php echo esc_attr($options[$key]); ?>"></label>
                        <?php endforeach; ?>
                        </div>
                        <?php sort_list('cards', $options['cards'], CARDS); ?>
                    </details>
                    <?php foreach (GROUPS + EXTRAS as $group=>$heading): ?>
                        <details><summary><?php echo esc_html($heading); ?></summary>
                            <?php if (isset(EXTRAS[$group])): ?>
                            <p>Visa exempelvis installationshjälp vid betalda köp. Sektionen visas bara om den har innehåll på kundens språk. Ange både knapptext och sökväg för en knapp.</p>
                            <div class="azt-rules">
                            <?php foreach (RULES as $field=>[$label,$choices]): ?>
                                <label><?php echo esc_html($label); ?>
                                    <select name="<?php echo esc_attr("extras[$group][$field]"); ?>"><?php choices($choices,$options['extras'][$group][$field]); ?></select>
                                </label>
                            <?php endforeach; ?>
                            </div>
                            <?php else: ?>
                            <fieldset><legend>Visa på sidan</legend>
                            <?php foreach (VISIBILITY[$group] as $key=>$label): ?>
                                <label><input type="checkbox" name="show[<?php echo esc_attr($key); ?>]" value="1" <?php checked(!in_array($key,$options['hidden'],true)); ?>><?php echo esc_html($label); ?></label>
                            <?php endforeach; ?>
                            </fieldset>
                            <?php endif; ?>
                            <?php if ($group==='meta') sort_list('summary', $options['summary'], VISIBILITY['meta']); ?>
                            <?php if ($group==='details'): ?><p>Visningsvalen påverkar standardmallen. Betalningsinstruktioner och andra tillägg kan visa egna uppgifter.</p><?php endif; ?>
                            <?php if ($group==='hero'): ?><p>Välj ett orderläge för att anpassa dess rubrik och meddelande.</p><?php endif; ?>
                            <?php foreach (LANGUAGES as $lang=>$name):
                                $defaults = copy_for(default_settings(), $lang);
                                $links = destinations(default_settings(), $lang); ?>
                                <div data-lang="<?php echo esc_attr($lang); ?>" <?php if ($language!==$lang) echo 'hidden'; ?>>
                                <h3><?php echo esc_html($name); ?></h3>
                                <?php foreach ($groups[$group] as $key=>[$label]):
                                    if ($group==='hero' && str_ends_with($key,'_badge')):
                                        $state = explode('_',$key)[0]; ?>
                                        <details data-state="<?php echo esc_attr($state); ?>"><summary><?php echo esc_html(STATES[$state]); ?></summary>
                                    <?php endif;
                                    $limit = text_limit($key);
                                    $value = $options['text'][$lang][$key] ?? $defaults[$key];
                                    $field = "text[$lang][$key]"; ?>
                                    <label><?php echo esc_html($label); ?>
                                        <?php if ($limit > 120): ?>
                                            <textarea name="<?php echo esc_attr($field); ?>" rows="3" maxlength="<?php echo (int)$limit; ?>" placeholder="<?php echo esc_attr($defaults[$key]); ?>"><?php echo esc_textarea($value); ?></textarea>
                                        <?php else: ?>
                                            <input type="text" name="<?php echo esc_attr($field); ?>" maxlength="<?php echo (int)$limit; ?>" value="<?php echo esc_attr($value); ?>" placeholder="<?php echo esc_attr($defaults[$key]); ?>">
                                        <?php endif; ?>
                                    </label>
                                    <?php if ($group==='hero' && str_ends_with($key,'_intro')) echo '</details>'; ?>
                                <?php endforeach; ?>
                                <?php if (isset(EXTRAS[$group])): ?>
                                    <label>Knappens sökväg<input type="text" name="<?php echo esc_attr("urls[$lang][$group]"); ?>" value="<?php echo esc_attr($options['urls'][$lang][$group] ?? ''); ?>" maxlength="1024" placeholder="/contact/"></label>
                                <?php elseif (isset(URLS[$group])): ?>
                                    <h3>Sökvägar på webbplatsen</h3><p>Ange till exempel /kontakt/. Tomt fält använder den visade adressen.</p>
                                    <?php foreach (URLS[$group] as $key=>$label): ?>
                                        <label><?php echo esc_html($label); ?><input type="text" name="<?php echo esc_attr("urls[$lang][$key]"); ?>" value="<?php echo esc_attr($options['urls'][$lang][$key] ?? ''); ?>" maxlength="1024" placeholder="<?php echo esc_attr($links[$key] ?: ($key === 'illustration' ? 'Inbyggd karta' : 'Ingen sida vald i WordPress')); ?>"></label>
                                        <?php if (in_array($key, ['logo','illustration'], true) && current_user_can('upload_files')): ?>
                                            <button type="button" class="button" data-media="<?php echo esc_url(home_url('/')); ?>">Välj bild från mediebiblioteket</button>
                                        <?php endif; ?>
                                    <?php endforeach; ?>
                                <?php endif; ?>
                                </div>
                            <?php endforeach; ?>
                        </details>
                    <?php endforeach; ?>
                    <button class="button" type="button" id="azt-reset">Återställ texter och länkar för valt redigeringsspråk</button>
                    <button class="button" type="button" id="azt-undo">Ångra osparade ändringar</button>
                </div>
                <section class="azt-preview">
                    <h2>Förhandsvisning <span id="azt-preview-lang"></span></h2>
                    <div class="azt-filters">
                        <label>Orderstatus <select name="sample"><?php choices(STATES,'paid'); ?></select></label>
                        <label>Vara <select name="kind"><?php choices(['physical'=>'Fysisk','digital'=>'Digital'],'physical'); ?></select></label>
                        <label>Skärm <select name="device"><?php choices(['desktop'=>'Dator','tablet'=>'Surfplatta','mobile'=>'Mobil','small'=>'Liten mobil'],'desktop'); ?></select></label>
                    </div>
                    <p id="azt-message" role="status">Exempelorder utan kunduppgifter. Inga köp eller spårningshändelser skapas.</p>
                    <div class="azt-frame"><iframe title="Exempel på kundens tacksida" sandbox="" referrerpolicy="no-referrer"></iframe></div>
                </section>
            </div>
        </form>
    </div>
    <?php
}
