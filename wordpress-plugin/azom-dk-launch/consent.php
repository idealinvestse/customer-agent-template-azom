<?php
namespace AzomDK\Launch;
defined('ABSPATH') || exit;

/**
 * The export hardcodes one Ads loader and a second config call after wp_head().
 * Only discard that exact pair when Site Kit already configured the identical ID.
 * Keep additional events, different destinations, consent defaults and Woo's GA tag.
 */
function deduplicate_ads(string $html): string {
    $end = strpos($html, '</head>');
    if ($end === false || !str_contains($html, 'id="google_gtagjs-js"')) {
        return $html;
    }
    $body = strpos($html, '<body', $end);
    $scope = $body !== false ? substr($html, 0, $body) : substr($html, 0, $end);
    $head = substr($html, 0, $end);
    $host = 'https://www.googletagmanager.com/gtag/js?id=';
    if (!preg_match('~<script id="google_gtagjs-js" src="' . preg_quote($host, '~')
        . '(AW-[0-9]+)"(?: async)?></script>~', $head, $site, PREG_OFFSET_CAPTURE)) {
        return $html;
    }
    $id = $site[1][0];
    $start = $site[0][1] + strlen($site[0][0]);
    $config = strpos($head, '<script id="google_gtagjs-js-after">', $start);
    $close = $config === false ? false : strpos($head, '</script>', $config);
    if ($close === false || !preg_match('~\bgtag\(["\x27]config["\x27],\s*["\x27]' . $id . '["\x27]\s*[,)]~',
        substr($head, $config, $close - $config))) {
        return $html;
    }
    $raw = '~(?:<!-- Google tag \(gtag\.js\) -->\s*)?<script async src="' . preg_quote($host, '~') . $id . '"></script>\s*'
        . '<script>\s*window\.dataLayer = window\.dataLayer \|\| \[\];\s*'
        . 'function gtag\(\)\{dataLayer\.push\(arguments\);\}\s*'
        . 'gtag\(\x27js\x27, new Date\(\)\);\s*gtag\(\x27config\x27, \x27' . $id . '\x27\);\s*</script>~';
    if (preg_match($raw, $scope, $old, PREG_OFFSET_CAPTURE, $close)) {
        return substr_replace($html, '', $old[0][1], strlen($old[0][0]));
    }
    return $html;
}

function cookie_button(bool $footer): string {
    $style = $footer ? 'display:block;background:transparent;border:0;text-align:left;padding:0;cursor:pointer' :
        'font:inherit;background:white;color:#315b24;border:1px solid currentColor;border-radius:6px;padding:8px 14px;cursor:pointer';
    return '<button type="button" class="cky-banner-element' . ($footer ? ' f01_link' : '') .
        '" style="' . $style . '">Cookieindstillinger</button>';
}

function consent_markup(string $html): string {
    $html = deduplicate_ads($html);
    if (!str_contains($html, '</body>')) {
        return $html;
    }
    $html = str_replace('class="banner-author">Vi bruger cookies. Ved at bruge hjemmesiden accepterer du vores brug af cookies.</a>',
        'class="banner-author">Læs om cookies og dine valg i vores privatlivspolitik.</a>', $html);
    if (!defined('WPMU_PLUGIN_DIR') || !is_readable(WPMU_PLUGIN_DIR . '/azom-dk-cookieyes.php')
        || str_contains($html, 'class="cky-banner-element')) {
        return $html;
    }
    if (is_privacy_policy()) {
        $heading = '<h2>Cookies og nyhedsbreve</h2>';
        $end = strpos($html, '</main>');
        $at = strpos($html, $heading);
        if ($at !== false && $end !== false && $at < $end) {
            $next = strpos($html, '<h2', $at + strlen($heading));
            $html = substr_replace($html, '<p>' . cookie_button(false) . '</p>', $next !== false && $next < $end ? $next : $end, 0);
        }
        return $html;
    }
    $link = 'class="f01_link">Privatliv<br></a>';
    if (substr_count($html, $link) === 1) {
        $html = str_replace($link, $link . cookie_button(true), $html);
    }
    return $html;
}

function consent_hooks(): void {
    if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'GET' || is_feed() || is_embed() || is_preview()
        || is_robots() || is_trackback() || isset($_GET['elementor-preview'])
        || wp_doing_cron() || wp_doing_ajax() || wp_is_json_request() || is_customize_preview()
        || (defined('DOING_AUTOSAVE') && DOING_AUTOSAVE) || (defined('XMLRPC_REQUEST') && XMLRPC_REQUEST)
        || get_template() !== 'azom-no-woocommerce-26-1-5' || (defined('REST_REQUEST') && REST_REQUEST)) {
        return;
    }
    if (function_exists('AzomDK\Search\register_html_filter')) {
        \AzomDK\Search\register_html_filter(__NAMESPACE__ . '\consent_markup');
    }
}
