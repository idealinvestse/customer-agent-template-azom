<?php
namespace AzomDK\Launch;
defined('ABSPATH') || exit;

function footer_lines(array $fallback): array {
    $p = published();
    return $p ? company_lines($p) : $fallback;
}

/** Only advertise national free delivery for a complete unrestricted Danish zone. */
function free_delivery(): bool {
    if (!wc_shipping_enabled() || get_woocommerce_currency() !== 'DKK'
        || !isset(WC()->countries->get_shipping_countries()['DK'])) {
        return false;
    }
    $zones = \WC_Shipping_Zones::get_zones();
    if (count($zones) !== 1) {
        return false;
    }
    $zone = reset($zones);
    $locations = array_values($zone['zone_locations'] ?? []);
    if (count($locations) !== 1 || $locations[0]->type !== 'country' || $locations[0]->code !== 'DK') {
        return false;
    }
    $methods = array_filter($zone['shipping_methods'] ?? [], static fn($m) => $m->is_enabled());
    if (count($methods) !== 1) {
        return false;
    }
    $method = reset($methods);
    return $method->id === 'free_shipping' && $method->get_option('requires', '') === ''
        && (float) $method->get_option('min_amount', '0') === 0.0
        && stripos($method->get_title(), 'hjemmelevering') !== false;
}

/** Add the delivery policy to the terms page only, inside the existing store entity. */
function store_schema($graph) {
    if (!is_array($graph) || !is_page('terms-of-use') || is_preview() || !free_delivery()) {
        return $graph;
    }
    foreach ($graph as $index => $item) {
        if (!is_array($item) || !in_array($item['@type'] ?? '', ['Organization','OnlineStore'], true)
            || ($item['@id'] ?? '') !== home_url('/#organization') || isset($item['hasShippingService'])) {
            continue;
        }
        $graph[$index]['hasShippingService'] = [
            '@type'=>'ShippingService', 'name'=>'Gratis hjemmelevering i hele Danmark',
            'fulfillmentType'=>'https://schema.org/FulfillmentTypeDelivery',
            'shippingConditions'=>[
                '@type'=>'ShippingConditions',
                'shippingDestination'=>['@type'=>'DefinedRegion', 'addressCountry'=>'DK'],
                'shippingRate'=>['@type'=>'MonetaryAmount', 'currency'=>'DKK', 'value'=>0],
            ],
        ];
    }
    return $graph;
}
