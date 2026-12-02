<?php

if (!defined('ABSPATH') && !defined('WP_UNINSTALL_PLUGIN')) {
    exit;
}

$azom_ops_cleanup_blog = static function (): void {
    global $wpdb;

    $options = [
        'azom_ops_bridge_nonce_table_version',
        'azom_ops_maintenance_until',
        'azom_ops_bridge_audit_log',
        'azom_ops_apply_lock',
        'azom_ops_apply_lock_atomic',
        'azom_ops_jobs',
    ];
    foreach ($options as $opt) {
        if (function_exists('delete_option')) {
            delete_option($opt);
        }
    }

    if (function_exists('delete_transient')) {
        delete_transient('azom_ops_apply_lock');
    }

    if (function_exists('wp_clear_scheduled_hook')) {
        wp_clear_scheduled_hook('azom_ops_run_job');
    }

    if (isset($wpdb) && method_exists($wpdb, 'query')) {
        $table = $wpdb->prefix . 'azom_ops_nonces';
        $wpdb->query("DROP TABLE IF EXISTS {$table}");

        if (method_exists($wpdb, 'prepare') && method_exists($wpdb, 'esc_like')) {
            $nonce_like = $wpdb->esc_like('azom_ops_nonce_') . '%';
            $rl_like = $wpdb->esc_like('_transient_azom_ops_rl_') . '%';
            $rl_timeout_like = $wpdb->esc_like('_transient_timeout_azom_ops_rl_') . '%';
            $rl_opt_like = $wpdb->esc_like('azom_ops_rl_opt_') . '%';
            $wpdb->query($wpdb->prepare("DELETE FROM {$wpdb->options} WHERE option_name LIKE %s", $nonce_like));
            $wpdb->query($wpdb->prepare("DELETE FROM {$wpdb->options} WHERE option_name LIKE %s", $rl_like));
            $wpdb->query($wpdb->prepare("DELETE FROM {$wpdb->options} WHERE option_name LIKE %s", $rl_timeout_like));
            $wpdb->query($wpdb->prepare("DELETE FROM {$wpdb->options} WHERE option_name LIKE %s", $rl_opt_like));
        } else {
            $wpdb->query("DELETE FROM {$wpdb->options} WHERE option_name LIKE 'azom_ops_nonce_%'");
        }
    }
};

if (function_exists('is_multisite') && is_multisite() && function_exists('get_sites') && function_exists('switch_to_blog') && function_exists('restore_current_blog')) {
    $site_ids = get_sites(['fields' => 'ids', 'number' => 0]);
    if (is_array($site_ids)) {
        foreach ($site_ids as $site_id) {
            switch_to_blog((int) $site_id);
            $azom_ops_cleanup_blog();
            restore_current_blog();
        }
    }
    if (function_exists('delete_site_option')) {
        delete_site_option('azom_ops_jobs');
        delete_site_option('azom_ops_bridge_audit_log');
    }
    if (function_exists('delete_site_transient')) {
        delete_site_transient('azom_ops_apply_lock');
    }
} else {
    $azom_ops_cleanup_blog();
}
