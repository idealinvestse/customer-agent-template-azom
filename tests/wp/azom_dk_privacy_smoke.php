<?php
// CLI only, included from the checkout fixture.
if (PHP_SAPI !== 'cli' || !defined('ABSPATH')) exit;
class WP_Post {
    public $post_type='page', $post_status='publish', $post_name='privatliv', $post_password='';
    public $ID=42, $post_content='<p>Personoplysninger</p>';
}
function home_url($path) { return 'https://azom.dk'.$path; }
function wp_parse_url($url,$part) { return parse_url($url,$part); }
function wp_strip_all_tags($html) { return strip_tags($html); }
require dirname(__DIR__,2).'/wordpress-plugin/azom-dk-privacy/azom-dk-privacy.php';
$options['wp_page_for_privacy_policy']=42;
$pages[42]=new WP_Post();
$url=end($filters['privacy_policy_url']);
$wcId=end($filters['woocommerce_privacy_policy_page_id']);
check(AzomDK\Privacy\policy()===$pages[42], 'selected page can change slug');
check($url('/privatliv/')==='/privatliv/' && $wcId(42)===42, 'both links use selected page');
foreach (['post_content'=>'<p>&nbsp;</p><!-- wp:paragraph -->','post_password'=>'closed','post_status'=>'draft'] as $key=>$value) {
    $pages[42]=new WP_Post();
    $pages[42]->$key=$value;
    check(!AzomDK\Privacy\policy() && $url('/privatliv/')==='' && $wcId(42)===0,'reject '.$key);
}
check($wcId(45)===45,'preserve independent policy overrides');
