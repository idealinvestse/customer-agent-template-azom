<?php
namespace AzomDK\Launch;
defined('ABSPATH') || exit;

function admin_link(): string {
    return admin_url('admin.php?page=' . SLUG);
}

function plugin_links(array $links): array {
    if (can_edit()) {
        array_unshift($links, '<a href="' . esc_url(admin_link()) . '">Butiksuppgifter</a>');
    }
    return $links;
}

function menu(): void {
    if (!can_edit()) {
        return;
    }
    $screen = add_submenu_page('woocommerce', 'Danmark – Butiksuppgifter', 'Danmark', 'manage_options',
        SLUG, __NAMESPACE__ . '\render_admin');
    if ($screen) {
        add_action('load-' . $screen, __NAMESPACE__ . '\load_page');
    }
}

function dashboard(): void {
    if (can_edit()) {
        wp_add_dashboard_widget('azom_dk_business', 'AZOM Danmark', __NAMESPACE__ . '\widget');
    }
}

function widget(): void {
    if (!can_edit()) {
        return;
    }
    $live = published();
    $state = $live ? 'Publicerat bolag · ' . $live['name'] : 'Bolagsuppgifterna väntar på bekräftelse.';
    if (option_profile(DRAFT)) {
        $state .= ' Det finns ett sparat utkast.';
    }
    echo '<p>' . esc_html($state) . '</p><p><a class="button" href="' . esc_url(admin_link()) .
        '">Butiksuppgifter och kontroller</a></p>';
}

/** Associate a form with exactly the company, address, store country and PDF settings it saw. */
function revision(bool $lock = false): string {
    global $wpdb;
    $keys = [PROFILE, DRAFT, INVOICE, 'wp_page_for_privacy_policy', 'woocommerce_default_country', 'woocommerce_store_address',
        'woocommerce_store_address_2', 'woocommerce_store_city', 'woocommerce_store_postcode'];
    $query = $wpdb->prepare(
        "SELECT option_name, option_value FROM {$wpdb->options} WHERE option_name IN (" .
        implode(',', array_fill(0, count($keys), '%s')) . ') ORDER BY option_name' . ($lock ? ' FOR UPDATE' : ''),
        ...$keys
    );
    $rows = $wpdb->get_results($query, ARRAY_A);
    if ($wpdb->last_error || !$rows) {
        return '';
    }
    $policy_id = 0;
    foreach ($rows as $row) {
        if (($row['option_name'] ?? '') === 'wp_page_for_privacy_policy') {
            $policy_id = (int) ($row['option_value'] ?? 0);
            break;
        }
    }
    $policy = $wpdb->get_row($wpdb->prepare(
        "SELECT ID,post_status,post_type,post_name,post_password,post_content FROM {$wpdb->posts} WHERE ID = %d" . ($lock ? ' FOR UPDATE' : ''),
        $policy_id
    ), ARRAY_A);
    return $wpdb->last_error ? '' : wp_hash(serialize([$rows, $policy]));
}

function invoice_supported(): bool {
    if (!defined('WPO_WCPDF_VERSION')) {
        return false;
    }
    $current = get_option(INVOICE, []);
    if (!is_array($current) || !$current) {
        return false;
    }
    foreach (['shop_name','shop_address_line_1','shop_address_line_2','shop_address_city',
        'shop_address_country','shop_address_postcode','shop_email_address','footer'] as $name) {
        if (isset($current[$name]) && !is_array($current[$name])) {
            return false;
        }
    }
    return true;
}

/** All profile writes use the same InnoDB transaction. No orders, tax settings or gateways are writable here. */
function write_changes(array $p, string $op, string $revision): string {
    global $wpdb;
    if (!can_edit() || $revision === '' || !in_array($op, ['draft','publish','discard'], true)) {
        return 'Du saknar behörighet eller behöver läsa om sidan.';
    }
    if ($wpdb->query('START TRANSACTION') === false) {
        return 'Det gick inte att starta lagringen.';
    }
    $changes = [];
    $page = null;
    try {
        if (!hash_equals(revision(true), $revision)) {
            $wpdb->query('ROLLBACK');
            return 'Uppgifterna har ändrats i en annan flik. Kopiera dina ändringar och ladda om sidan innan du sparar.';
        }
        $changes[DRAFT] = $op === 'draft' ? $p : [];
        if ($op === 'publish') {
            if (publication_errors($p)) {
                throw new \RuntimeException('validation');
            }
            $page = policy_page();
            if (!$page) {
                $wpdb->query('ROLLBACK');
                return 'Välj och publicera integritetssidan (privatlivspolitik) utan lösenordsskydd innan du publicerar.';
            }
            if (!current_user_can('edit_post', $page->ID) || !current_user_can('publish_pages')) {
                $wpdb->query('ROLLBACK');
                return 'Du saknar behörighet att uppdatera och publicera integritetssidan.';
            }
            $body = next_policy($page->post_content, published(), $p);
            if ($body === null) {
                $wpdb->query('ROLLBACK');
                return 'Bolagsavsnittet på integritetssidan har ändrats. Granska texten i sidredigeraren innan du publicerar.';
            }
            $changes += woo_address($p);
            if ($p['invoice'] === '1') {
                if (!invoice_supported()) {
                    throw new \RuntimeException('invoice');
                }
                $changes[INVOICE] = invoice_settings(get_option(INVOICE), $p);
            }
            $changes[PROFILE] = $p;
        }
        foreach ($changes as $key => $value) {
            if (get_option($key, null) !== $value) {
                if ($key === DRAFT || $key === PROFILE) {
                    update_option($key, $value, false);
                } else {
                    update_option($key, $value);
                }
                if (get_option($key, null) !== $value) {
                    throw new \RuntimeException('readback');
                }
            }
        }
        if ($page && $body !== $page->post_content) {
            $saved = wp_update_post(wp_slash(['ID'=>$page->ID, 'post_content'=>$body]), true);
            if (is_wp_error($saved) || $saved !== $page->ID
                || next_policy((string) get_post_field('post_content', $page->ID, 'raw'), $p, $p) === null) {
                throw new \RuntimeException('policy readback');
            }
        }
        if ($wpdb->query('COMMIT') === false) {
            throw new \RuntimeException('commit');
        }
        return '';
    } catch (\Throwable $e) {
        $wpdb->query('ROLLBACK');
        if ($page) {
            clean_post_cache($page->ID);
        }
        foreach (array_keys($changes) as $key) {
            wp_cache_delete($key, 'options');
        }
        wp_cache_delete('alloptions', 'options');
        wp_cache_delete('notoptions', 'options');
        return 'Kunde inte spara alla uppgifter. Kontrollera inställningarna och försök igen.';
    }
}

function process_form(array $input): array {
    $op = is_string($input['operation'] ?? null) ? $input['operation'] : '';
    $revision = is_string($input['version'] ?? null) ? $input['version'] : '';
    if (!can_edit() || !is_array($input['profile'] ?? null)) {
        return [[], ['form'=>'Du behöver läsa om sidan.']];
    }
    [$p, $errors] = read_form($input['profile']);
    if ($op === 'discard') {
        $errors = [];
    } elseif ($op === 'publish') {
        $errors += publication_errors($p);
        if (($input['confirmed'] ?? null) !== '1') {
            $errors['confirmed'] = 'Bekräfta att uppgifterna är kontrollerade innan de publiceras.';
        }
        if ($p['invoice'] === '1' && !invoice_supported()) {
            $errors['invoice'] = 'Kontrollera PDF-tillägget eller avmarkera PDF-uppdateringen.';
        }
    }
    if (!$errors && ($error = write_changes($p, $op, $revision))) {
        $errors['form'] = $error;
    }
    return [$p, $errors];
}

function load_page(): void {
    if (!can_edit()) {
        wp_die('Åtkomst nekad.', '', ['response'=>403]);
    }
    add_action('admin_enqueue_scripts', static function (): void {
        wp_enqueue_style(SLUG, plugins_url('assets/admin.css', FILE), [], VERSION);
        wp_enqueue_script(SLUG, plugins_url('assets/admin.js', FILE), [], VERSION, true);
    });
    if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST') {
        return;
    }
    check_admin_referer(FORM);
    $input = wp_unslash($_POST);
    [$data, $errors] = process_form($input);
    if (!$errors) {
        $saved_op = is_string($input['operation'] ?? null) ? $input['operation'] : '';
        wp_safe_redirect(add_query_arg('saved', $saved_op, admin_link()), 303);
        exit;
    }
    $GLOBALS['azom_dk_form'] = [$data, $errors, is_string($input['version'] ?? null) ? $input['version'] : ''];
}

function render_admin(): void {
    if (!can_edit()) {
        wp_die('Åtkomst nekad.', '', ['response'=>403]);
    }
    require_once __DIR__ . '/checks.php';
    $live = published();
    $draft = option_profile(DRAFT);
    [$attempt, $errors, $version] = $GLOBALS['azom_dk_form'] ?? [[], [], revision()];
    $page = policy_page();
    $reference = $page && !$live ? (existing_identity($page->post_content)['data'] ?? []) : [];
    $data = ($attempt ?: ($draft ?: ($live ?: $reference))) + defaults();
    $saved = is_string($_GET['saved'] ?? null) ? $_GET['saved'] : '';
    $success = [
        'draft'=>'Utkastet är sparat. Inget har ändrats för besökare eller i WooCommerce.',
        'publish'=>'Bolaget är publicerat. Kontrollera sidfoten, integritetssidan och valda butiksinställningar.',
        'discard'=>'Utkastet har tagits bort. Publicerade uppgifter är oförändrade.',
    ][$saved] ?? '';
    require __DIR__ . '/view.php';
}
