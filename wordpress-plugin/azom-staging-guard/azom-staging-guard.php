<?php
/**
 * Plugin Name: Azom Staging Guard (MU)
 * Plugin URI:  https://azom.no
 * Description: Fail-safe Must-Use staging guard: sinks outbound mail, disables live WooCommerce payment gateways and webhooks, enforces noindex/robots/X-Robots-Tag, and displays an admin bar staging banner. Activates ONLY when WP_ENVIRONMENT_TYPE is 'staging' or AZOM_STAGING_GUARD_FORCE is true.
 * Version:     1.0.0
 * Author:      Azom Ops
 * License:     GPL-2.0-or-later
 */

if (!defined('ABSPATH')) {
    exit;
}

// Fail-safe activation gate: never accidentally break production if mis-copied.
$azom_staging_is_staging = (function_exists('wp_get_environment_type') && wp_get_environment_type() === 'staging')
    || (defined('AZOM_STAGING_GUARD_FORCE') && (bool) AZOM_STAGING_GUARD_FORCE);

if (!$azom_staging_is_staging) {
    return;
}

if (!defined('AZOM_STAGING_GUARD_ACTIVE')) {
    define('AZOM_STAGING_GUARD_ACTIVE', true);
}
if (!defined('AZOM_STAGING_MAIL_SINK')) {
    define('AZOM_STAGING_MAIL_SINK', true);
}

if (!class_exists('Azom_Staging_Guard')) {
    final class Azom_Staging_Guard {
        public const MAIL_LOG_OPTION = 'azom_staging_mail_sink_log';
        public const MAIL_LOG_MAX_ENTRIES = 50;
        public const SAFE_OFFLINE_GATEWAYS = [
            'cod',
            'bacs',
            'cheque',
        ];
        public const LIVE_PAYMENT_GATEWAYS = [
            'kco',
            'klarna_payments',
            'vipps',
            'stripe',
            'svea_checkout',
            'paypal',
            'ppcp-gateway',
            'dibs_easy',
            'nets_easy',
            'woocommerce_payments',
        ];
        public const TEST_MODE_FLAGS = [
            'testmode',
            'sandbox',
            'sandbox_on',
            'developermode',
            'testmode_no',
            'testmode_se',
            'testmode_fi',
            'testmode_dk',
        ];

        public static function register(): void {
            // 1. Sink all outbound wp_mail() with zero-PII ring buffer audit.
            add_filter('pre_wp_mail', [self::class, 'sink_wp_mail'], PHP_INT_MAX, 2);

            // 2. Neutralize WooCommerce email transport callback.
            add_filter('woocommerce_mail_callback', [self::class, 'noop_woo_mail_callback'], PHP_INT_MAX);

            // 3. Block all WooCommerce outbound webhook deliveries.
            $false_cb = function_exists('__return_false')
                ? '__return_false'
                : static function (): bool {
                    return false;
                };
            add_filter('woocommerce_webhook_should_deliver', $false_cb, PHP_INT_MAX);

            // 4. Strip live WooCommerce payment gateways unless testmode/sandbox or explicitly allowed.
            add_filter('woocommerce_available_payment_gateways', [self::class, 'filter_payment_gateways'], PHP_INT_MAX, 1);

            // 5. Force search engines off (blog_public = '0', robots.txt Disallow: /, X-Robots-Tag).
            add_filter('pre_option_blog_public', [self::class, 'force_blog_public_zero'], PHP_INT_MAX);
            add_filter('robots_txt', [self::class, 'force_disallow_robots_txt'], PHP_INT_MAX, 2);
            add_filter('wp_headers', [self::class, 'add_noindex_wp_header'], PHP_INT_MAX, 1);
            add_action('send_headers', [self::class, 'send_noindex_header'], PHP_INT_MAX);

            // 6. Visible admin bar badge on staging copies.
            add_action('admin_bar_menu', [self::class, 'add_admin_bar_badge'], 999);
            add_action('wp_head', [self::class, 'output_admin_bar_badge_css'], 99);
            add_action('admin_head', [self::class, 'output_admin_bar_badge_css'], 99);
        }

        public static function sink_wp_mail($return, $atts): bool {
            unset($return);
            $subject_len = 0;
            if (is_array($atts) && isset($atts['subject']) && is_string($atts['subject'])) {
                $subject_len = strlen($atts['subject']);
            }
            // Zero recipient PII: log ONLY UTC timestamp and subject length.
            if (function_exists('get_option') && function_exists('update_option')) {
                $log = get_option(self::MAIL_LOG_OPTION, []);
                if (!is_array($log)) {
                    $log = [];
                }
                array_unshift($log, [
                    'ts'          => gmdate('Y-m-d\TH:i:s\Z'),
                    'subject_len' => $subject_len,
                ]);
                if (count($log) > self::MAIL_LOG_MAX_ENTRIES) {
                    $log = array_slice($log, 0, self::MAIL_LOG_MAX_ENTRIES);
                }
                update_option(self::MAIL_LOG_OPTION, $log, false);
            }
            return true;
        }

        public static function noop_woo_mail_callback($callback): callable {
            unset($callback);
            return static function (): bool {
                return true;
            };
        }

        public static function allowed_gateways_override(): array {
            if (!defined('AZOM_STAGING_ALLOWED_GATEWAYS')) {
                return [];
            }
            $raw = AZOM_STAGING_ALLOWED_GATEWAYS;
            if (is_array($raw)) {
                $items = $raw;
            } elseif (is_string($raw)) {
                $items = explode(',', $raw);
            } else {
                return [];
            }
            $out = [];
            foreach ($items as $item) {
                if (is_string($item)) {
                    $id = strtolower(trim($item));
                    if ($id !== '') {
                        $out[$id] = true;
                    }
                }
            }
            return array_keys($out);
        }

        private static function is_truthy_test_flag($val): bool {
            if ($val === true || $val === 1) {
                return true;
            }
            if (is_string($val)) {
                $norm = strtolower(trim($val));
                return in_array($norm, ['yes', 'true', '1'], true);
            }
            return false;
        }

        private static function is_gateway_test_or_sandbox($gw, string $gw_id = ''): bool {
            if (!is_object($gw)) {
                return false;
            }
            foreach (self::TEST_MODE_FLAGS as $flag) {
                if (isset($gw->$flag) && self::is_truthy_test_flag($gw->$flag)) {
                    return true;
                }
                if (isset($gw->settings) && is_array($gw->settings) && array_key_exists($flag, $gw->settings)) {
                    if (self::is_truthy_test_flag($gw->settings[$flag])) {
                        return true;
                    }
                }
                if (method_exists($gw, 'get_option')) {
                    $val = $gw->get_option($flag, 'no');
                    if (self::is_truthy_test_flag($val)) {
                        return true;
                    }
                }
            }
            if ($gw_id === 'ppcp-gateway' && function_exists('get_option')) {
                $ppcp = get_option('woocommerce-ppcp-settings', null);
                if (is_array($ppcp) && array_key_exists('sandbox_on', $ppcp) && self::is_truthy_test_flag($ppcp['sandbox_on'])) {
                    return true;
                }
            }
            return false;
        }

        public static function filter_payment_gateways($gateways) {
            if (!is_array($gateways)) {
                return $gateways;
            }
            $allowed_override = self::allowed_gateways_override();
            foreach ($gateways as $key => $gw) {
                $gw_id = strtolower(trim((string) ((is_object($gw) && isset($gw->id)) ? $gw->id : $key)));
                if ($gw_id === '') {
                    unset($gateways[$key]);
                    continue;
                }
                if (in_array($gw_id, self::SAFE_OFFLINE_GATEWAYS, true)) {
                    continue;
                }
                if (in_array($gw_id, $allowed_override, true)) {
                    continue;
                }
                if (self::is_gateway_test_or_sandbox($gw, $gw_id)) {
                    continue;
                }
                unset($gateways[$key]);
            }
            return $gateways;
        }

        public static function force_blog_public_zero(): string {
            return '0';
        }

        public static function force_disallow_robots_txt($output = '', $public = false): string {
            unset($output, $public);
            return "User-agent: *\nDisallow: /\n";
        }

        public static function add_noindex_wp_header($headers) {
            if (!is_array($headers)) {
                $headers = [];
            }
            $headers['X-Robots-Tag'] = 'noindex, nofollow, noarchive';
            return $headers;
        }

        public static function send_noindex_header(): void {
            if (!headers_sent()) {
                header('X-Robots-Tag: noindex, nofollow, noarchive', true);
            }
        }

        public static function add_admin_bar_badge($wp_admin_bar): void {
            if (!is_object($wp_admin_bar) || !method_exists($wp_admin_bar, 'add_node')) {
                return;
            }
            $wp_admin_bar->add_node([
                'id'    => 'azom-staging-badge',
                'title' => '<span class="azom-staging-badge-pill">STAGING-KOPIA — Ej produktion</span>',
                'meta'  => [
                    'class' => 'azom-staging-badge',
                    'title' => 'Staging-miljö skyddad av Azom Staging Guard (e-post, webhooks och live-betalningar blockerade)',
                ],
            ]);
        }

        public static function output_admin_bar_badge_css(): void {
            if (function_exists('is_admin_bar_showing') && !is_admin_bar_showing()) {
                return;
            }
            echo '<style id="azom-staging-guard-bar-css">'
                . '#wp-admin-bar-azom-staging-badge .azom-staging-badge-pill{'
                . 'background:linear-gradient(90deg,#d63638,#e65100);color:#fff;font-weight:700;'
                . 'padding:2px 10px;border-radius:3px;letter-spacing:0.3px;display:inline-block;line-height:1.4;'
                . '}</style>' . "\n";
        }
    }

    Azom_Staging_Guard::register();
}
