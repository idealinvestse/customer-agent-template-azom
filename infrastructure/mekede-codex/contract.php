<?php
declare(strict_types=1);

use Azom\Mekede\AI;
use Azom\Mekede\AICopy;
use Azom\Mekede\Codex;

if (PHP_SAPI !== 'cli' || defined('ABSPATH')) {
    exit(1);
}
define('ABSPATH', __DIR__);
$plugin = __DIR__ . '/../../wordpress-plugin/azom-mekede/includes/';
require_once $plugin . 'AI.php';
require_once $plugin . 'Codex.php';

$contracts = [];
for ($i = 0; $i <= AI::MAX_REFERENCES; ++$i) {
    $contracts[] = Codex::contract((new AICopy(['kind' => 'player'], '', $i))->request());
}
echo json_encode($contracts, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR);
