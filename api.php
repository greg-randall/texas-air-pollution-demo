<?php
// Read-only JSON API over incidents.db, which build_dashboard.py writes next to this file.
//   api.php?meta=1                          snapshot metadata (window, source revision, checks, reviews)
//   api.php?start=YYYY-MM-DD&end=YYYY-MM-DD incidents starting in that range, without per-entry detail
//   api.php?id=N                            one incident with every saved contaminant entry
declare(strict_types=1);

function fail(int $status, string $message): never
{
    http_response_code($status);
    header('Content-Type: application/json; charset=utf-8');
    echo json_encode(['error' => $message]);
    exit;
}

function validDay(string $value): bool
{
    $day = DateTimeImmutable::createFromFormat('!Y-m-d', $value);
    return $day !== false && $day->format('Y-m-d') === $value;
}

if ($_SERVER['REQUEST_METHOD'] !== 'GET' && $_SERVER['REQUEST_METHOD'] !== 'HEAD') {
    fail(405, 'GET only');
}
$path = __DIR__ . '/incidents.db';
if (!is_file($path)) {
    fail(503, 'incidents.db is missing; run build_dashboard.py');
}
$db = new SQLite3($path, SQLITE3_OPEN_READONLY);
$db->enableExceptions(true);

$meta = [];
$result = $db->query('SELECT key, value FROM meta');
while ($row = $result->fetchArray(SQLITE3_ASSOC)) {
    $meta[$row['key']] = $row['value'];
}
$version = json_decode($meta['data_version'], true);
$window = json_decode($meta['window'], true);

// Same query string against the same build gives the same bytes, so let browsers revalidate cheaply.
$etag = '"' . $version . '-' . md5($_SERVER['QUERY_STRING'] ?? '') . '"';
header('ETag: ' . $etag);
header('Cache-Control: no-cache');
if (($_SERVER['HTTP_IF_NONE_MATCH'] ?? '') === $etag) {
    http_response_code(304);
    exit;
}
header('Content-Type: application/json; charset=utf-8');
if (function_exists('ob_gzhandler')) {
    ob_start('ob_gzhandler');
}

if (isset($_GET['meta'])) {
    $parts = [];
    foreach ($meta as $key => $value) {
        $parts[] = json_encode($key) . ':' . $value;
    }
    echo '{' . implode(',', $parts) . '}';
    exit;
}

if (isset($_GET['pollutants'])) {
    // Every pollutant that can be searched: its key, label, and how many incidents report it.
    $rows = [];
    $result = $db->query('SELECT key, label, incidents, listed FROM pollutant_index ORDER BY incidents DESC, label');
    while ($row = $result->fetchArray(SQLITE3_ASSOC)) {
        $rows[] = ['key' => $row['key'], 'label' => $row['label'], 'incidents' => (int)$row['incidents'],
                   'listed' => (bool)$row['listed']];
    }
    echo json_encode(['pollutants' => $rows]);
    exit;
}

if (isset($_GET['pollutant'])) {
    // Reviewed amounts for one pollutant outside the listed five, keyed by incident ID.
    $key = (string)$_GET['pollutant'];
    if ($key === '' || strlen($key) > 300) {
        fail(400, 'pollutant must be a pollutant key');
    }
    $statement = $db->prepare('SELECT incident_id, pounds, status, entry_count, reasons, source_rows
                               FROM measures WHERE pollutant = :key ORDER BY incident_id');
    $statement->bindValue(':key', $key, SQLITE3_TEXT);
    $rows = $statement->execute();
    echo '{"measures":{';
    $first = true;
    while ($row = $rows->fetchArray(SQLITE3_ASSOC)) {
        echo ($first ? '' : ',') . '"' . $row['incident_id'] . '":{"pounds":' . json_encode($row['pounds'])
            . ',"status":' . json_encode($row['status']) . ',"entry_count":' . (int)$row['entry_count']
            . ',"reasons":' . $row['reasons'] . ',"source_rows":' . $row['source_rows'] . '}';
        $first = false;
    }
    echo '}}';
    exit;
}

if (isset($_GET['id'])) {
    $id = filter_var($_GET['id'], FILTER_VALIDATE_INT);
    if ($id === false) {
        fail(400, 'id must be an integer');
    }
    $statement = $db->prepare('SELECT full FROM incidents WHERE incident_id = :id');
    $statement->bindValue(':id', $id, SQLITE3_INTEGER);
    $row = $statement->execute()->fetchArray(SQLITE3_NUM);
    if ($row === false) {
        fail(404, 'no such incident');
    }
    echo $row[0];
    exit;
}

$start = (string)($_GET['start'] ?? $window['start']);
$end = (string)($_GET['end'] ?? $window['end']);
if (!validDay($start) || !validDay($end) || $start > $end) {
    fail(400, 'start and end must be YYYY-MM-DD dates with start not after end');
}
// iso holds local timestamps like 2024-01-31T14:05:00, so the end day is a strict upper bound on the next day.
$before = (new DateTimeImmutable($end))->modify('+1 day')->format('Y-m-d');
$statement = $db->prepare('SELECT lean FROM incidents WHERE iso >= :start AND iso < :before ORDER BY iso, incident_id');
$statement->bindValue(':start', $start, SQLITE3_TEXT);
$statement->bindValue(':before', $before, SQLITE3_TEXT);
$rows = $statement->execute();
echo '{"incidents":[';
$first = true;
while ($row = $rows->fetchArray(SQLITE3_NUM)) {
    echo ($first ? '' : ',') . $row[0];
    $first = false;
}
echo ']}';
