<?php
namespace AzomDK\Privacy;
defined('ABSPATH') || exit;
$logo = '/images/Azom_Logo_Green.svg';
$terms = function_exists('wc_get_page_permalink') ? wc_get_page_permalink('terms', '') : '';
?><!doctype html>
<html <?php language_attributes(); ?>>
<head>
<meta charset="<?php bloginfo('charset'); ?>">
<meta name="viewport" content="width=device-width,initial-scale=1">
<?php wp_head(); ?>
<style>
body.azdp {margin:0;background:#f4f6f9;color:#202735;font:16px/1.65 system-ui,sans-serif}
.azdp .azdp-head {background:#202735}
.azdp .azdp-nav {display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;max-width:900px;margin:auto;padding:16px 5%}
.azdp .azdp-nav a {display:inline-flex;align-items:center;min-height:44px;font-weight:600;color:#263953;text-decoration:underline;text-underline-offset:4px}
.azdp .azdp-head a {color:white}
.azdp #azdp-main {width:92%;max-width:780px;margin:clamp(16px,4vw,48px) auto 0;padding:clamp(20px,5vw,56px);box-sizing:border-box;background:white;border-radius:16px;box-shadow:0 6px 26px #162d4d0b;overflow-wrap:anywhere}
.azdp #azdp-main :is(h1,h2,h3) {font:700 1.25rem/1.3 system-ui,sans-serif;color:#202735;margin:1.75em 0 .55em;text-transform:none;letter-spacing:normal}
.azdp #azdp-main h1 {font-size:clamp(1.7rem,5vw,2.4rem);margin:0 0 .6em;border-left:5px solid #91bf48;padding-left:.5em}
.azdp #azdp-main :is(p,li) {color:inherit;font:inherit;margin:0 0 .9em}
.azdp #azdp-main a {color:#355c1b;text-underline-offset:3px;text-decoration:underline}
.azdp :is(.azdp-nav,#azdp-main) a:focus-visible {outline:3px solid currentColor;outline-offset:3px}
</style>
</head>
<body <?php body_class('azdp'); ?>>
<?php wp_body_open(); ?>
<header class="azdp-head">
    <nav class="azdp-nav" aria-label="Hovedmenu">
        <a href="<?= esc_url(home_url('/')) ?>"><?php if (is_readable(get_template_directory().$logo)): ?>
            <img src="<?= esc_url(get_template_directory_uri().$logo) ?>" width="129" height="39" alt="Azom">
        <?php else: ?>AZOM<?php endif; ?></a>
        <a href="<?= esc_url(home_url('/contact/')) ?>">Kundeservice</a>
    </nav>
</header>
<main id="azdp-main">
    <?php while (have_posts()): the_post(); ?>
        <h1><?= esc_html(get_the_title()) ?></h1>
        <?php the_content(); ?>
    <?php endwhile; ?>
</main>
<footer class="azdp-nav">
    <a href="<?= esc_url(home_url('/shop/')) ?>">Til butikken</a>
    <?php if ($terms): ?><a href="<?= esc_url($terms) ?>">Handelsbetingelser</a><?php endif; ?>
</footer>
<?php wp_footer(); ?>
</body>
</html>
