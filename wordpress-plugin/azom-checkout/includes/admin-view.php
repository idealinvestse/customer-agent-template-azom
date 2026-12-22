<?php
namespace Azom\Checkout;
defined('ABSPATH') || exit;
?>
<div id="azck-admin" class="wrap">
    <h1>Kassa</h1>
    <hr class="wp-header-end">
    <p>Anpassa utseende och texter här. Betalning och frakt hanteras i WooCommerce.</p>
    <?php if (in_array($_GET['saved']??'', ['yes','reset'], true)): ?><div id="ck-saved" class="notice notice-success is-dismissible" role="status"><p><?= $_GET['saved']==='reset'?'Grundinställningarna har återställts.':'Kassans inställningar har sparats.' ?></p></div><?php endif; ?>
    <form method="post" id="azck-form" action="<?= esc_url(admin_url('admin.php?page='.SLUG)) ?>">
        <button type="submit" hidden>Spara</button>
        <?php wp_nonce_field('azck-save'); ?>
        <input type="hidden" name="version" value="<?= esc_attr(revision($s)) ?>">
        <input type="hidden" name="azck_panel" value="oversikt">
        <div class="ck-bar">
            <nav aria-label="Kassans inställningar">
                <?php foreach (panels() as $key=>$name): ?><a href="#azck-<?= $key ?>"><?= esc_html($name) ?></a><?php endforeach; ?>
            </nav>
            <button type="button" class="button" hidden id="ck-preview-jump">Förhandsvisa</button>
            <div class="ck-buttons">
                <span id="ck-state-save" role="status"></span>
                <button id="ck-dirty" type="button" hidden aria-haspopup="dialog" title="Granska osparade ändringar"></button>
                <button class="button" type="button" hidden id="ck-revert">Ångra allt</button>
                <button class="button button-primary" type="submit">Spara ändringar</button>
            </div>
            <p id="ck-save-error" class="ck-warn" role="alert" hidden></p>
        </div>
        <div class="ck-grid">
            <div>
                <section id="azck-oversikt" class="ck-panel">
                    <div class="ck-card ck-status">
                        <div class="ck-row">
                            <h2>Butikskontroll</h2>
                            <span class="ck-tag <?= $pending?'ck-attention':'' ?>"><?= $pending?count($pending).' att se över':'Inga anmärkningar' ?></span>
                        </div>
                        <?php check_list($pending,false); ?>
                        <?php if ($passed): ?>
                            <details>
                                <summary>Godkända kontroller (<?= count($passed) ?>)</summary>
                                <?php check_list($passed,true); ?>
                            </details>
                        <?php endif; ?>
                        <p>Utgår från sparade inställningar. Avtal och genomförda köp kontrolleras separat. <a href="#azck-test">Se testguiden →</a></p>
                    </div>
                    <div class="ck-card">
                        <h2>Grundinställningar</h2>
                        <?php toggle($s,'enabled'); ?>
                        <div class="ck-pair"><?php choice($s,'language');choice($s,'layout'); ?></div>
                        <p>Kundspråket gäller <a href="#azck-texter">Azoms texter</a>. WooCommerce och betaltjänsten styr sina egna fält.</p>
                        <p id="ck-inactive" class="ck-warn" <?= $s['enabled']?'hidden':'' ?>>När Azoms kassa är avstängd används temats kassa. Dina inställningar finns kvar.</p>
                    </div>
                    <div class="ck-card">
                        <h2>Betalningar</h2>
                        <?php gateway_card($kco,'Kustom Checkout');gateway_card($kp,'Klarna Payments'); ?>
                        <p><a href="#azck-kustom">Kustom Checkout</a> hanterar hela kassan. Välj Klarna i Kustoms portal om det ingår i avtalet. <a href="#azck-klarna">Klarna Payments</a> är ett separat alternativ i WooCommerce.</p>
                    </div>
                </section>
                <section id="azck-utseende" class="ck-panel">
                    <div class="ck-card">
                        <h2>Design och navigering</h2>
                        <div class="ck-pair">
                            <?php choice($s,'header');choice($s,'spacing'); ?>
                            <label class="ck-field">Knapp och aktivt steg<input type="color" name="azck[accent]" value="<?= esc_attr($s['accent']) ?>"></label>
                            <label class="ck-field">Hörnradie i pixlar (0–24)<input type="number" inputmode="numeric" min="0" max="24" name="azck[radius]" value="<?= (int)$s['radius'] ?>" required></label>
                        </div>
                        <p>Textfärgen på knappen anpassas automatiskt. Betaltjänster kan använda egna knappar.</p>
                        <?php foreach (['progress','back','links'] as $k) toggle($s,$k); ?>
                    </div>
                    <div class="ck-card">
                        <h2>Orderöversikt</h2>
                        <?php foreach (['pictures','sku','edit'] as $k) toggle($s,$k); ?>
                        <p>Ändringslänken gäller den vanliga WooCommerce-kassan. Kustom har egna val för orderrader och antal.</p>
                    </div>
                    <div class="ck-card">
                        <h2>Kundservice</h2>
                        <?php toggle($s,'contact');toggle($s,'help'); ?>
                        <?php $availableContact=false; ?>
                        <label class="ck-field">Kontaktsida<select name="azck[contact_page]">
                            <option value="0">Automatiskt (/contact/)</option>
                            <?php foreach ($pages as $page): if ($page->post_password) continue;
                                if ($page->ID===$s['contact_page']) $availableContact=true; ?>
                            <option value="<?= (int)$page->ID ?>" <?php selected($page->ID,$s['contact_page']); ?>><?= esc_html($page->post_title) ?></option>
                            <?php endforeach; ?>
                        </select></label>
                        <p>Kontakten visas bara när målsidan är publicerad och öppen för besökare.</p>
                        <?php if ($s['contact_page'] && !$availableContact): ?>
                            <p class="ck-warn">Din tidigare kontaktsida är inte tillgänglig. Om du sparar utan att välja en ny sida används det automatiska valet.</p>
                        <?php endif; ?>
                        <p id="ck-contact-note" class="ck-warn" role="status" hidden>Vi hittar ingen öppen kontaktsida på /contact/. Välj en sida ovan för att visa kundservice och hjälp.</p>
                    </div>
                </section>
                <section id="azck-texter" class="ck-panel">
                    <div class="ck-card">
                        <h2>Kundtexter</h2>
                        <p>Välj språk att redigera. Språket som visas i butiken väljs under <a href="#azck-oversikt">Översikt</a>. Ett tomt fält använder standardtexten.</p>
                        <div class="ck-pair" hidden id="ck-find">
                            <label class="ck-field">Redigera och förhandsvisa<select id="ck-language" name="azck_editor"><option value="da">Danska</option><option value="nb">Norska (bokmål)</option></select></label>
                            <label class="ck-field">Sök text<input type="search" id="ck-filter" placeholder="Till exempel rubrik"></label>
                        </div>
                        <div class="ck-row" id="ck-filter-tools" hidden>
                            <label class="ck-toggle"><input type="checkbox" id="ck-custom"><span>Bara egna texter</span></label>
                            <button type="button" class="ck-link" id="ck-clear-filter" hidden>Rensa filter</button>
                        </div>
                        <p id="ck-hits" role="status"></p>
                        <?php foreach (['da'=>'Danska','nb'=>'Norska (bokmål)'] as $lang=>$name): ?>
                        <div data-lang="<?= $lang ?>"><h3><?= esc_html($name) ?></h3>
                            <div class="ck-pair">
                            <?php foreach (copybook() as $k=>$row): ?>
                                <?php $limit=text_limit($k); $id='ck-'.$lang.'-'.$k; $text=$s['texts'][$lang][$k]??''; ?>
                                <div class="ck-field ck-copy <?= $limit>65?'ck-wide':'' ?>">
                                    <div class="ck-row">
                                        <label for="<?= esc_attr($id) ?>"><?= esc_html($row[0]) ?></label>
                                        <button class="ck-link" type="button" data-standard hidden aria-label="<?= esc_attr('Använd standardtext för '.$row[0]) ?>">Använd standard</button>
                                    </div>
                                    <?php if ($limit>65): ?>
                                        <textarea id="<?= esc_attr($id) ?>" name="azck[texts][<?= $lang ?>][<?= esc_attr($k) ?>]" lang="<?= $lang ?>" rows="3"
                                            maxlength="<?= (int)$limit ?>" placeholder="<?= esc_attr($row[$lang==='nb'?2:1]) ?>"><?= esc_textarea($text) ?></textarea>
                                    <?php else: ?>
                                        <input type="text" id="<?= esc_attr($id) ?>" name="azck[texts][<?= $lang ?>][<?= esc_attr($k) ?>]" lang="<?= $lang ?>"
                                            value="<?= esc_attr($text) ?>" maxlength="<?= (int)$limit ?>" placeholder="<?= esc_attr($row[$lang==='nb'?2:1]) ?>">
                                    <?php endif; ?>
                                </div>
                            <?php endforeach; ?>
                            </div>
                        </div>
                        <?php endforeach; ?>
                        <p>Betalknappens bindande ordalydelse, logotyper och avtalstexter styrs av WooCommerce och betaltjänsten.</p>
                    </div>
                </section>
                <section id="azck-kustom" class="ck-panel">
                    <div class="ck-card">
                        <h2>Kustom Checkout</h2>
                        <p>Tidigare Klarna Checkout. Den inbäddade kassan hanterar kunduppgifter och betalning. Välj Kustom först bland <a href="<?= esc_url(wc_link('checkout')) ?>">betalmetoderna</a> när hela flödet är testat.</p>
                        <?php gateway_card($kco,'Kustom för WooCommerce'); ?>
                        <?php if ($kco['active'] && version_compare($kco['version'],'2.19.0','>=') && class_exists('WC_Klarna_Order_Management')): ?>
                            <p class="ck-warn"><strong>Kontrollera orderhanteringen.</strong> Det separata tillägget Klarna Order Management är aktivt. Kustom hoppar då över sin inbyggda orderhantering. Testa debitering och återbetalning för både nya och äldre order i en testbutik innan du byter.</p>
                        <?php endif; ?>
                        <?php if ($kco['active']):
                            $opts=$kco['options'];
                            $layout=['one_column_checkout'=>'En kolumn','two_column_right'=>'Höger','two_column_left'=>'Vänster','two_column_left_sf'=>'Vänster, Storefront'];
                            $summary=['woo'=>'WooCommerce','iframe'=>'Kustom','both'=>'Båda'];
                            ?>
                            <dl class="ck-list">
                                <dt>Kassaflöde</dt><dd><?= ($opts['checkout_flow']??'embedded')==='redirect'?'Omdirigering':'Inbäddat' ?></dd>
                                <dt>Leverantörens layout</dt><dd><?= esc_html($layout[$opts['checkout_layout']??'two_column_right']??'Ej identifierad') ?></dd>
                                <dt>Orderöversikt</dt><dd><?= esc_html($summary[$opts['show_subtotal_detail']??'woo']??'Ej identifierad') ?></dd>
                                <dt>Fraktval i Kustom</dt><dd><?= ($opts['shipping_methods_in_iframe']??'')==='yes'?'Ja':'Nej' ?></dd>
                                <dt>Antalsreglage</dt><dd><?= match($opts['quantity_fields']??'') {'yes'=>'Ja','no'=>'Nej',default=>'Ej angivet'} ?></dd>
                                <dt>Tvinga alltid Kustom</dt><dd><?= ($opts['force_payment_method']??'')==='yes'?'Ja':'Nej' ?></dd>
                            </dl>
                        <?php endif; ?>
                        <?php choice($s,'kco_layout'); ?>
                        <p>Placeringen gäller inbäddad kassa med separat ordersammanställning. Mobilen följer Kustoms eget flöde. Inställningar för frakt, antal och andra betalsätt ändras i betalmodulen.</p>
                    </div>
                    <div class="ck-card">
                        <h2>Färger i Kustom</h2>
                        <?php toggle($s,'kco_style'); ?>
                        <p>När valet är avstängt sparas din palett här och Kustom använder sina ordinarie färger. När det är på skickas färgerna till nya och uppdaterade kassasessioner.</p>
                        <?php palette($s,'kco',colors()); ?>
                        <label class="ck-field">Hörnradie i pixlar (0–24)<input type="number" inputmode="numeric" min="0" max="24" required name="azck[kco][radius_border]" value="<?= (int)$s['kco']['radius_border'] ?>"></label>
                        <p>Betalmodulen bestämmer hur värdena används. Kontrollera resultatet i testläge. <a href="https://docs.kustom.co/checkout/checkout-options/" target="_blank" rel="noopener">Kustoms designval ↗</a></p>
                    </div>
                </section>
                <section id="azck-klarna" class="ck-panel">
                    <div class="ck-card">
                        <h2>Klarna Payments</h2>
                        <p>För dig som behåller WooCommerces adressformulär och vill erbjuda Klarna som betalmetod. Det här är en separat integration med egna behörigheter.</p>
                        <?php gateway_card($kp,'Klarna för WooCommerce'); ?>
                        <p>Om du använder Kustom som huvudkassa, kontrollera först om avtalet redan omfattar Klarna. Undvik att visa samma betalsätt två gånger.</p>
                        <p>Hantera vid behov expressköp, inloggning och produktmeddelanden i Klarnas officiella tillägg. Kontrollera marknad och samtycke före aktivering.</p>
                    </div>
                    <div class="ck-card">
                        <h2>Färger i Klarnas betalruta</h2>
                        <?php toggle($s,'kp_style'); ?>
                        <p>Färgerna används bara när Klarna för WooCommerce skapar eller uppdaterar en kompatibel betalningssession. De aktiverar inget betalsätt.</p>
                        <?php palette($s,'kp',kp_colors()); ?>
                        <p><a href="https://docs.klarna.com/platform/woocommerce/payments/klarna-payments-module/" target="_blank" rel="noopener">Klarnas installationsguide ↗</a></p>
                    </div>
                </section>
                <section id="azck-test" class="ck-panel">
                    <div class="ck-card">
                        <h2>Innan du tar emot betalningar</h2>
                        <p>Gör testerna i en isolerad testbutik. Testläge på den publika butiken kan exponera testbetalningar för kunder.</p>
                        <ol class="ck-steps">
                            <li>Kontrollera DK-avtal, DKK och rätt marknad i leverantörens portal. Ange testuppgifterna enbart i betalmodulen.</li>
                            <li>Kontrollera frakt med danskt postnummer, moms, rabattkod, gästköp, villkor och integritetspolicy.</li>
                            <li>Undanta kassa, varukorg, WooCommerce AJAX och återanrop från sidcache. Kontrollera att skydd och samtyckesverktyg tillåter nödvändiga anrop.</li>
                            <li>Testa godkänd, nekad, väntande och avbruten betalning på mobil och dator. Byt betalsätt. Kontrollera att ett köp ger exakt en order och rätt kvitto.</li>
                            <li>Kontrollera återanrop, orderstatus, lager, debitering vid leverans, avbokning och återbetalning. Bestäm vilket system som hanterar varje steg.</li>
                            <li>Verifiera före öppning att rätt produktionsuppgifter och betalmetoder är valda. Kontrollera i en ny kundsession.</li>
                        </ol>
                        <p><a href="https://docs.kustom.co/partners/woocommerce/" target="_blank" rel="noopener">Kustom för WooCommerce ↗</a> · <a href="https://docs.klarna.com/platform/woocommerce/resources/developer-tools/testing-payments/before-you-test/" target="_blank" rel="noopener">Testa Klarna ↗</a></p>
                    </div>
                    <div class="ck-card">
                        <h2>Återställ kassans design</h2>
                        <p>Ersätter tilläggets texter, färger och val med grundinställningarna. Kassadesignen slås på igen. Inga ordrar eller betaluppgifter ändras.</p>
                        <label class="ck-toggle"><input type="checkbox" name="azck_confirm" value="1">Jag vill återställa alla val i Azoms kassa</label>
                        <button class="button" type="submit" name="azck_reset" value="1" formnovalidate>Återställ grundinställningar</button>
                    </div>
                </section>
                <input type="hidden" name="azck_complete" value="1">
                <button class="button button-primary ck-bottom-save" type="submit">Spara ändringar</button>
            </div>
            <aside>
                <section class="ck-card">
                    <div class="ck-row"><h2>Förhandsvisning</h2><span class="ck-tag" id="ck-state"></span></div>
                    <noscript>Aktivera JavaScript för att se förhandsvisningen.</noscript>
                    <div hidden id="ck-live">
                        <label class="ck-field">Exempelvy<select id="ck-mode">
                            <?php foreach (['woo'=>'WooCommerce','kco'=>'Kustom Checkout','kp'=>'Klarna Payments','none'=>'Utan betalmetod'] as $value=>$label): ?>
                                <option value="<?= $value ?>" <?php selected($mode,$value); ?>><?= esc_html($label) ?></option>
                            <?php endforeach; ?>
                        </select></label>
                        <label class="ck-toggle" id="ck-narrow"><input id="ck-mobile" type="checkbox"><span>Visa mobilvy</span></label>
                        <div id="ck-demo" data-contact="<?= (int)(bool)contact_url(['contact_page'=>0]) ?>"
                             data-iframe-only="<?= (int)(($kco['options']['show_subtotal_detail']??'woo')==='iframe') ?>"
                             data-native="<?= match($kco['options']['checkout_layout']??'') {'two_column_left','two_column_left_sf'=>'left','one_column_checkout'=>'stack',default=>'right'} ?>">
                            <div class="ck-head"><strong>AZOM</strong><span data-show="contact" data-text="contact"></span></div>
                            <div class="ck-body">
                                <span data-show="back" data-text="back"></span>
                                <strong data-text="heading"></strong>
                                <div data-show="progress"><span data-text="cart"></span> → <b data-text="checkout"></b> → <span data-text="receipt"></span></div>
                                <p data-text="intro"></p>
                                <div class="ck-example">
                                    <div class="ck-order"><strong data-text="summary"></strong>
                                        <div class="ck-row"><span data-show="pictures" class="dashicons dashicons-car"></span><span>AZOM DLR<br><small data-show="sku"><span data-text="sku"></span> 103017</small></span><b>3.569 kr.</b></div>
                                        <span data-show="edit" data-text="edit"></span>
                                    </div>
                                    <div class="ck-box">
                                        <b data-text="billing"></b><div class="ck-line"></div>
                                        <b data-text="payment"></b>
                                        <div class="ck-choice"><i>✓</i> <span id="ck-method"></span></div>
                                        <span class="ck-terms"></span>
                                        <div class="ck-pay">Betal</div>
                                        <div data-text="unavailable"></div>
                                    </div>
                                </div>
                                <div data-show="help"><b data-text="help"></b><div data-text="hint"></div><span data-text="ask"></span></div>
                                <div data-show="links">
                                    <?php foreach (['terms'=>wc_get_page_permalink('terms',''),'privacy'=>get_privacy_policy_url()] as $key=>$url):
                                        if ($url && $url!==home_url('/')): ?><span data-text="<?= $key ?>"></span><?php endif;
                                    endforeach; ?>
                                </div>
                            </div>
                        </div>
                        <p id="ck-preview-note"></p>
                    </div>
                    <p>Exempelvyn ändrar inga betalmetoder. Leverantören styr sin betalruta.</p>
                    <p><a href="<?= esc_url(wc_get_checkout_url()) ?>" target="_blank" rel="noopener">Se sparad kassa ↗</a> · Lägg först en vara i varukorgen.</p>
                </section>
            </aside>
        </div>
    </form>
    <dialog id="ck-review" aria-labelledby="ck-review-title">
        <div class="ck-row"><h2 id="ck-review-title">Osparade ändringar</h2><button class="button" type="button" id="ck-close">Stäng</button></div>
        <p>Alla avsnitt sparas samtidigt. Välj en inställning för att redigera den.</p>
        <ul></ul>
    </dialog>
</div>
