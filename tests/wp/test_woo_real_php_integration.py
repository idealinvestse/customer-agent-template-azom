"""Real PHP CLI integration tests for the WooCommerce isolated runtime harness (Phase 8 / P0.1)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _TESTS_WP_DIR.parent
for _p in (_TESTS_WP_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from ecom_ops.integrations.wp.woo_runtime import (  # noqa: E402
    execute_woo_php_runtime,
    resolve_php_binary,
)
from ecom_ops.wp_ops.woo_dev_engine import (  # noqa: E402
    ALL_PURCHASE_FLOW_SCENARIOS,
    EXTENDED_PURCHASE_FLOW_SCENARIOS,
    build_synthetic_order_fixture,
    render_order_confirmation_sandbox,
    run_purchase_flow_matrix,
)

pytestmark = pytest.mark.skipif(
    resolve_php_binary() is None,
    reason="Local PHP CLI binary required for real-PHP integration tests",
)


def _dk_thankyou_workspace_files(*, broken_call: bool = False) -> dict[str, str]:
    broken_stmt = "$order->undefined_incident_method_xyz();" if broken_call else ""
    php_code = f"""<?php
if ( ! defined( 'ABSPATH' ) ) {{
    exit;
}}
function azom_dk_custom_thankyou( $order_id ) {{
    if ( ! function_exists( 'wc_get_order' ) || ! function_exists( 'wc_price' ) || ! class_exists( 'WC_Order' ) ) {{
        return;
    }}
    $oid = absint( $order_id );
    if ( $oid <= 0 ) {{
        echo '<div class="woocommerce-order woocommerce-notice">Ordren blev ikke fundet.</div>';
        return;
    }}
    $order = wc_get_order( $oid );
    if ( ! $order instanceof WC_Order ) {{
        echo '<div class="woocommerce-order woocommerce-notice">Ordren blev ikke fundet.</div>';
        return;
    }}
    {broken_stmt}
    $supplied_key = isset( $_GET['key'] ) ? (string) $_GET['key'] : '';
    $expected_key = (string) $order->get_order_key();
    if ( $supplied_key === '' || ! hash_equals( $expected_key, $supplied_key ) ) {{
        echo '<div class="woocommerce-order woocommerce-notice--error">Ugyldig ordrenøgle.</div>';
        return;
    }}
    $customer_id = (int) $order->get_customer_id();
    $current_uid = function_exists( 'get_current_user_id' ) ? (int) get_current_user_id() : 0;
    if ( $customer_id > 0 && $current_uid !== $customer_id ) {{
        echo '<div class="woocommerce-order woocommerce-notice--error">Adgang nægtet for denne ordre.</div>';
        return;
    }}
    $by_key = wc_get_order_id_by_order_key( $expected_key );
    if ( $by_key > 0 && $by_key !== $order->get_id() ) {{
        return;
    }}
    if ( function_exists( 'wp_enqueue_style' ) ) {{
        wp_enqueue_style( 'azom-dk-thankyou', '/wp-content/themes/demo/thankyou.css' );
        wp_add_inline_style(
            'azom-dk-thankyou',
            '@media (max-width: 768px) {{ .azom-ty-dashboard {{ grid-template-columns: 1fr; }} }}'
        );
    }}
    $is_ty = function_exists( 'is_order_received_page' ) ? is_order_received_page() : true;
    $status = method_exists( $order, 'get_status' ) ? (string) $order->get_status() : 'processing';
    $created = method_exists( $order, 'get_date_created' ) ? $order->get_date_created() : null;
    $date_lbl = ( $created && method_exists( $created, 'date_i18n' ) ) ? $created->date_i18n( 'j. F Y' ) : '';
    echo '<style>@media (max-width: 768px) {{ .azom-ty-dashboard {{ display: grid; gap: 12px; }} }}</style>';
    echo '<section class="woocommerce-order azom-ty-dashboard" data-order-id="' . (int) $order->get_id() . '" data-is-ty="' . ( $is_ty ? '1' : '0' ) . '">';
    if ( $status === 'failed' ) {{
        echo '<p class="woocommerce-notice woocommerce-notice--error">Betaling mislykkedes. <a class="button pay" href="#pay">Prøv betaling igen</a></p>';
    }} elseif ( $status === 'pending' ) {{
        echo '<p class="woocommerce-notice">Afventer betaling for din ordre.</p>';
    }} else {{
        echo '<h2>Tak for din bestilling #' . (int) $order->get_id() . '</h2>';
    }}
    echo '<p class="azom-ty-delivery">Leveringstid: 1-3 hverdage (' . htmlspecialchars( $date_lbl, ENT_QUOTES, 'UTF-8' ) . ')</p>';
    echo '<ul class="azom-ty-items">';
    foreach ( $order->get_items() as $item ) {{
        $pname = method_exists( $item, 'get_name' ) ? (string) $item->get_name() : '';
        $qty = method_exists( $item, 'get_quantity' ) ? (int) $item->get_quantity() : 1;
        $line_total = method_exists( $item, 'get_total' ) ? (float) $item->get_total() : 0.0;
        $prod = method_exists( $item, 'get_product' ) ? $item->get_product() : null;
        $img_id = ( $prod && method_exists( $prod, 'get_image_id' ) ) ? (int) $prod->get_image_id() : 0;
        $img_html = $img_id > 0 && function_exists( 'wp_get_attachment_image' )
            ? wp_get_attachment_image( $img_id, 'thumbnail' )
            : ( function_exists( 'wc_placeholder_img' ) ? wc_placeholder_img( 'thumbnail' ) : '' );
        $guide = method_exists( $item, 'get_meta' ) ? (string) $item->get_meta( 'guide_url', true ) : '';
        echo '<li>' . $img_html . '<span>' . htmlspecialchars( $pname, ENT_QUOTES, 'UTF-8' ) . ' × ' . $qty . '</span>';
        echo '<span>' . wc_price( $line_total, array( 'currency' => $order->get_currency() ) ) . '</span>';
        if ( $guide !== '' ) {{
            echo ' <a href="' . htmlspecialchars( $guide, ENT_QUOTES, 'UTF-8' ) . '">Installationsguide</a>';
        }}
        echo '</li>';
    }}
    echo '</ul>';
    echo '<div class="azom-ty-totals" data-currency="' . htmlspecialchars( $order->get_currency(), ENT_QUOTES, 'UTF-8' ) . '">';
    echo '<span>Subtotal: ' . wc_price( $order->get_subtotal(), array( 'currency' => $order->get_currency() ) ) . '</span>';
    echo '<span>Rabat: ' . wc_price( $order->get_discount_total(), array( 'currency' => $order->get_currency() ) ) . '</span>';
    echo '<span>Fragt: ' . wc_price( $order->get_shipping_total(), array( 'currency' => $order->get_currency() ) ) . '</span>';
    echo '<span>Moms: ' . wc_price( $order->get_total_tax(), array( 'currency' => $order->get_currency() ) ) . '</span>';
    echo '<strong>I alt: ' . wc_price( $order->get_total(), array( 'currency' => $order->get_currency() ) ) . '</strong>';
    echo '</div>';
    echo '<div class="azom-ty-accessories"><h3>Relevant tilbehør</h3><a href="/produkt/mount/">Dash Mount Tilbehør</a></div>';
    echo '<p><a class="azom-contact-cta" href="/kontakt/">Kontakt kundeservice</a></p>';
    echo '</section>';
}}
add_action( 'woocommerce_thankyou', 'azom_dk_custom_thankyou', 20, 1 );
"""
    return {
        "style.css": "/* Theme Name: Azom DK Child\nTemplate: store\nVersion: 1.0.0\n*/\n",
        "functions.php": php_code,
    }


def _sample_dk_catalog() -> list[dict[str, Any]]:
    return [
        {
            "id": 101,
            "name": "Trådløs CarPlay Boks Pro",
            "sku": "CARPLAY-PRO",
            "price": 1290.0,
            "image_url": "https://azom.dk/wp-content/uploads/carplay-pro.jpg",
            "guide_url": "https://azom.dk/guide/carplay-pro",
        },
        {
            "id": 102,
            "name": "Bakkamera Adapter",
            "sku": "CAM-ADAPT-02",
            "price": 490.0,
            "image_url": "https://azom.dk/wp-content/uploads/cam-adapt.jpg",
            "guide_url": "https://azom.dk/guide/cam-adapt",
        },
    ]


def test_dk_thankyou_extension_passes_all_13_real_php_scenarios(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    catalog = _sample_dk_catalog()
    files = _dk_thankyou_workspace_files(broken_call=False)

    matrix = run_purchase_flow_matrix(
        files,
        currency="DKK",
        locale="da_DK",
        catalog_items=catalog,
        require_all_sections=True,
        runtime_executor=execute_woo_php_runtime,
        include_extended=True,
    )

    assert matrix["status"] == "passed"
    assert matrix["full_matrix_verified"] is True
    assert matrix["runtime_verified"] is True
    assert matrix["failed_scenarios"] == []
    assert matrix["php_errors"] == []
    assert matrix["guide_isolation_verified"] is True

    expected_count = len(ALL_PURCHASE_FLOW_SCENARIOS) + len(EXTENDED_PURCHASE_FLOW_SCENARIOS)
    assert expected_count == 13
    assert len(matrix["scenario_results"]) == expected_count
    assert all(row["passed"] and row["runtime_executed"] for row in matrix["scenario_results"])

    paid = render_order_confirmation_sandbox(
        files,
        build_synthetic_order_fixture("paid_order", currency="DKK", locale="da_DK", catalog_items=catalog),
        viewport="both",
        require_all_sections=True,
        runtime_executor=execute_woo_php_runtime,
        catalog_products=catalog,
    )
    assert paid["passed"] is True
    assert paid["pricing_verified"] is True
    assert paid["images_verified"] is True
    assert "DKK" in paid["rendered_html"] or "kr." in paid["rendered_html"]
    assert "1290" in paid["rendered_html"]
    assert "carplay-pro.jpg" in paid["rendered_html"]
    assert "https://azom.dk/guide/carplay-pro" in paid["rendered_html"]


def test_broken_php_thankyou_extension_fails_fail_closed_in_real_php(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    catalog = _sample_dk_catalog()
    broken_files = _dk_thankyou_workspace_files(broken_call=True)

    matrix = run_purchase_flow_matrix(
        broken_files,
        scenarios=["paid_order", "guest_checkout", "logged_in_customer"],
        currency="DKK",
        locale="da_DK",
        catalog_items=catalog,
        runtime_executor=execute_woo_php_runtime,
    )

    assert matrix["passed"] is False
    assert matrix["full_matrix_verified"] is False
    assert "paid_order" in matrix["failed_scenarios"]
    assert matrix["php_errors"]
    assert any(
        "undefined_incident_method_xyz" in str(err.get("message") or "")
        for err in matrix["php_errors"]
    )


def test_multi_order_product_isolation_and_currency_variants_in_real_php(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_WP_SANDBOX", "1")
    catalog = _sample_dk_catalog()
    files = _dk_thankyou_workspace_files(broken_call=False)

    order_b_fixture = build_synthetic_order_fixture(
        "paid_order",
        currency="DKK",
        locale="da_DK",
        catalog_items=[catalog[1]],
    )
    res_b = render_order_confirmation_sandbox(
        files,
        order_b_fixture,
        viewport="both",
        require_all_sections=True,
        runtime_executor=execute_woo_php_runtime,
        catalog_products=[catalog[1]],
    )
    assert res_b["passed"] is True
    assert "Bakkamera Adapter" in res_b["rendered_html"]
    assert "https://azom.dk/guide/cam-adapt" in res_b["rendered_html"]
    assert "Trådløs CarPlay Boks Pro" not in res_b["rendered_html"]
    assert "https://azom.dk/guide/carplay-pro" not in res_b["rendered_html"]

    for curr, loc in (("DKK", "da_DK"), ("NOK", "nb_NO"), ("SEK", "sv_SE"), ("EUR", "fi_FI")):
        fx = build_synthetic_order_fixture("paid_order", currency=curr, locale=loc, catalog_items=catalog)
        rendered = render_order_confirmation_sandbox(
            files,
            fx,
            viewport="both",
            runtime_executor=execute_woo_php_runtime,
            catalog_products=catalog,
        )
        assert rendered["passed"] is True
        assert f'data-currency="{curr}"' in rendered["rendered_html"]
