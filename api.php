<?php
// Read-only JSON API over incidents.db, which build_dashboard.py writes next to this file.
//   api.php?v=V&start=&end=&county=&facility=&q=&pollutant=&left_out=&sort=&order=&offset=&limit=
//                                           one page of filtered, sorted incidents with counts (see list_response)
//   api.php?v=V&view=facilities&...&sort=count|pounds&order=&offset=&limit=
//                                           the same selection grouped by facility (see facilities_response)
//   api.php?v=V&format=csv&...[&view=facilities]
//                                           every row of the selection as a CSV download (see csv_response)
//   api.php?meta=1                          snapshot metadata (window, source revision, checks, reviews)
//   api.php?start=YYYY-MM-DD&end=YYYY-MM-DD incidents starting in that range, without per-entry detail
//   api.php?id=N                            one incident with every saved contaminant entry
declare(strict_types=1);

function fail(int $status, string $message): never
{
    http_response_code($status);
    header('Content-Type: application/json; charset=utf-8');
    header('Cache-Control: no-store');
    echo json_encode(['error' => $message]);
    exit;
}

/** A query parameter as a string; '' when absent; 400 when sent as an array. */
function param(array $get, string $name): string
{
    $value = $get[$name] ?? '';
    if (!is_string($value)) {
        fail(400, $name . ' must be a single value');
    }
    return $value;
}

function validDay(string $value): bool
{
    $day = DateTimeImmutable::createFromFormat('!Y-m-d', $value);
    return $day !== false && $day->format('Y-m-d') === $value;
}

/**
 * The incidents a request selects, as SQL: the same rules as the old page's geography() and selection().
 * Returns 'from' (incidents i, with measures m joined when a pollutant is chosen), 'geo' (date, facility, county and
 * search conditions), 'where' (geo plus the left-out rule: the base set), 'rows' (base incidents that have an amount
 * for the chosen pollutant), 'rule' and 'has_amount' (the left-out rule and the amount test on their own), 'join' (the
 * measures join, or ''), 'weight' and 'micro' (the amount as text and as micro-pounds), 'under' (1 when the amount
 * is "<0.01": filed above zero, rounded to 0.00 and stored as 0), 'record' (the row JSON, with
 * an unlisted pollutant's measure added) and 'params' (named values for all of them). Fails with 400 on bad input.
 */
function selection_sql(array $get): array
{
    $db = $GLOBALS['db'];
    $window = $GLOBALS['window'];
    $start = param($get, 'start') === '' ? $window['start'] : param($get, 'start');
    $end = param($get, 'end') === '' ? $window['end'] : param($get, 'end');
    if (!validDay($start) || !validDay($end) || $start > $end) {
        fail(400, 'start and end must be YYYY-MM-DD dates with start not after end');
    }
    // iso holds local timestamps like 2024-01-31T14:05:00, so the end day is a strict upper bound on the next day.
    $before = (new DateTimeImmutable($end))->modify('+1 day')->format('Y-m-d');
    $params = [':start' => $start, ':before' => $before];
    $geo = ['i.iso >= :start', 'i.iso < :before'];
    $facility = param($get, 'facility');
    if ($facility !== '') {
        if (!preg_match('/^RN[0-9]{9}$/D', $facility)) {
            fail(400, 'facility must be an RN like RN100000001');
        }
        $geo[] = 'i.facility_rn = :facility';
        $params[':facility'] = $facility;
    }
    $county = param($get, 'county');
    if ($county !== '') {
        if (!preg_match('/^[A-Za-z ]+$/D', $county)) {
            fail(400, 'county must be letters and spaces');
        }
        $known = $db->prepare('SELECT 1 FROM incidents WHERE county = :county LIMIT 1');
        $known->bindValue(':county', $county, SQLITE3_TEXT);
        if ($known->execute()->fetchArray() === false) {
            fail(400, 'county is not a county in the data');
        }
        $geo[] = 'i.county = :county';
        $params[':county'] = $county;
    }
    // The page trims and lowercases the search; search_text is lowercase. instr, unlike LIKE, has no wildcards.
    if (!mb_check_encoding(param($get, 'q'), 'UTF-8')) {
        fail(400, 'q must be valid UTF-8');
    }
    $q = mb_strtolower(preg_replace('/^[\s\p{Z}\x{FEFF}]+|[\s\p{Z}\x{FEFF}]+$/u', '', param($get, 'q')) ?? '', 'UTF-8');
    if ($q !== '') {
        // "search_text IS NOT NULL" is always true; it lets SQLite use the partial index that holds search_text.
        $geo[] = 'i.search_text IS NOT NULL AND instr(i.search_text, :q) > 0';
        $params[':q'] = $q;
    }
    $leftOut = param($get, 'left_out');
    if (!in_array($leftOut, ['', '0', '1'], true)) {
        fail(400, 'left_out must be 1 or 0');
    }
    if ($leftOut === '1') {
        $rule = 'i.eligible = 0';
    } elseif (preg_match('/^[1-9][0-9]{0,17}$/', $q)) {
        // A search that is exactly an incident ID also shows that incident when it is left out.
        // Written so the index on (eligible, iso, ...) still serves it: "+" keeps SQLite from splitting the OR.
        $rule = 'i.eligible IN (0, 1) AND (+i.eligible = 1 OR i.incident_id = :qid)';
        $params[':qid'] = (int)$q;
    } else {
        $rule = 'i.eligible = 1';
    }
    $where = implode(' AND ', $geo) . ' AND ' . $rule;
    $selection = ['from' => 'incidents i', 'geo' => implode(' AND ', $geo), 'where' => $where, 'rows' => $where,
                  'rule' => $rule, 'has_amount' => '1', 'join' => '', 'weight' => "json_extract(i.record, '$.total_pounds')", 'micro' => 'i.total_micro',
                  'under' => 'i.total_under_hundredth',
                  'record' => 'i.record', 'pollutant' => null, 'params' => $params];
    $label = param($get, 'pollutant');
    if ($label !== '') {
        $statement = $db->prepare('SELECT key, listed FROM pollutant_index WHERE label = :label');
        $statement->bindValue(':label', $label, SQLITE3_TEXT);
        $found = $statement->execute()->fetchArray(SQLITE3_NUM);
        if ($found === false) {
            fail(400, 'pollutant must be a pollutant label');
        }
        $selection['params'][':pkey'] = $found[0];
        $selection['join'] = 'LEFT JOIN measures m ON m.pollutant = :pkey AND m.incident_id = i.incident_id';
        $selection['from'] = 'incidents i ' . $selection['join'];
        $selection['has_amount'] = 'm.pounds IS NOT NULL';
        $selection['rows'] = $where . ' AND m.pounds IS NOT NULL';
        $selection['weight'] = 'm.pounds';
        $selection['micro'] = 'm.micro';
        $selection['under'] = 'm.under_hundredth';
        $selection['pollutant'] = ['key' => $found[0], 'label' => $label, 'listed' => (bool)$found[1]];
        if (!$found[1]) {
            // Records carry only the listed five; add this pollutant's measure under its label, as the old page did.
            $selection['params'][':label'] = $label;
            $selection['record'] = "CASE WHEN m.incident_id IS NULL THEN i.record ELSE json_set(i.record, '$.pollutants',"
                . ' json((SELECT json_group_object(k, json(v)) FROM ('
                . "SELECT key AS k, value AS v FROM json_each(i.record, '$.pollutants') UNION ALL SELECT :label,"
                . " json_object('pounds', m.pounds, 'under_hundredth', json(CASE WHEN m.under_hundredth THEN 'true' ELSE 'false' END),"
                . " 'status', m.status, 'entry_count', m.entry_count,"
                . " 'reasons', json(m.reasons), 'source_rows', json(m.source_rows)))))) END";
        }
    }
    return $selection;
}

/** Run SQL with whichever of these named values it uses. */
function run(string $sql, array $params): SQLite3Result
{
    $statement = $GLOBALS['db']->prepare($sql);
    foreach ($params as $name => $value) {
        if (preg_match('/' . preg_quote($name, '/') . '\b/', $sql)) {
            $statement->bindValue($name, $value, is_int($value) ? SQLITE3_INTEGER : SQLITE3_TEXT);
        }
    }
    return $statement->execute();
}

/** 400 without v; 409 when v is not the data version this database holds. */
function check_version(array $get): void
{
    $v = param($get, 'v');
    if ($v === '') {
        fail(400, 'v is required');
    }
    if ($v !== substr($GLOBALS['version'], 0, 8)) {
        http_response_code(409);
        header('Content-Type: application/json; charset=utf-8');
        header('Cache-Control: no-store');
        echo json_encode(['error' => 'data updated', 'reload' => true]);
        exit;
    }
}

/** Headers shared by every versioned response: fixed for a given v, so browsers and caches may keep it for a year. */
function versioned_headers(string $type, float $ms): void
{
    header('Content-Type: ' . $type);
    header('Cache-Control: public, max-age=31536000');
    header('Server-Timing: db;dur=' . number_format($ms, 1, '.', ''));
}

/**
 * A summed amount as text: an exact micro-pound integer with this many decimals (0 to 2; every stored amount is whole
 * hundredths of a pound), or "<0.01" when the sum is 0 only because it holds amounts filed above zero that rounded to 0.00.
 */
function pounds_text(?int $micro, int $scale, int $under): ?string
{
    if ($micro === null) {
        return null;
    }
    if ($micro === 0 && $under === 1) {
        return '<0.01';
    }
    $whole = (string)intdiv($micro, 1000000);
    return $scale > 0 ? $whole . '.' . substr(str_pad((string)($micro % 1000000), 6, '0', STR_PAD_LEFT), 0, min($scale, 2)) : $whole;
}

/** SQL: how many decimals an all-pollutant total in micro-pounds needs, one or two (every stored total has a decimal point). */
function micro_scale(string $micro): string
{
    return "CASE WHEN $micro IS NULL THEN NULL WHEN $micro % 100000 = 0 THEN 1 ELSE 2 END";
}

/**
 * The selection grouped by facility, like the old page's grouped(), already in order. Each group: rn, name, counties
 * (the counties' names), incidents, unknown (incidents without an amount), pounds (text or null), all_pounds (the
 * all-pollutant total of the same incidents), held (incidents whose amount is under review). The pounds are sums of
 * the integer micro columns, so exact sums of the stored two-decimal amounts ("<0.01" when the sum is 0 only because of
 * amounts filed above zero that rounded to 0.00). A facility whose amounts are all withheld is not listed, but its held incidents
 * are counted in 'held'. Returns ['facilities' => [group...], 'held' => N, 'name' => fn(rn): the facility's name, which is
 * read only when asked for (the groups' own 'name' stays null)]. Only the first $need are put in name order.
 * A search is read once into a temporary table, as in list_response.
 */
function facility_groups(array $get, array $s, string $sort, string $order, int $need): array
{
    $params = $s['params'];
    if (isset($params[':q'])) {
        $GLOBALS['db']->exec('PRAGMA temp_store = MEMORY');
        run('CREATE TEMP TABLE hits AS SELECT i.incident_id, i.eligible, i.iso, i.total_micro, i.total_under_hundredth,'
            . " i.facility_rn, i.facility_name, i.county FROM incidents i WHERE i.eligible IN (0, 1) AND {$s['geo']}", $params);
        $from = "temp.hits i {$s['join']}";
        $rows = "{$s['rule']} AND {$s['has_amount']}";
        $base = $s['rule'];
    } else {
        $from = $s['from'];
        $rows = $s['rows'];
        $base = $s['where'];
    }
    $scale = $s['pollutant'] === null ? micro_scale('i.total_micro')
        : "CASE WHEN m.under_hundredth = 1 OR instr(m.pounds, '.') = 0 THEN 0 ELSE length(m.pounds) - instr(m.pounds, '.') END";
    // Grouped from the narrow covering index, which has no facility name: names are read below, only where they decide.
    $result = run("SELECT i.facility_rn AS rn, json_group_array(DISTINCT i.county) AS counties,"
                  . " COUNT(*) AS incidents, COUNT(*) - COUNT({$s['micro']}) AS unknown, SUM({$s['micro']}) AS micro,"
                  . " MAX($scale) AS scale, MAX({$s['under']}) AS under, SUM(i.total_micro) AS all_micro,"
                  . ' MAX(' . micro_scale('i.total_micro') . ') AS all_scale, MAX(i.total_under_hundredth) AS all_under'
                  . " FROM $from WHERE $rows GROUP BY i.facility_rn", $params);
    $groups = [];
    while ($row = $result->fetchArray(SQLITE3_ASSOC)) {
        $counties = json_decode($row['counties'], true);
        sort($counties);
        $groups[$row['rn']] = ['rn' => $row['rn'], 'name' => null, 'counties' => $counties,
            'incidents' => $row['incidents'], 'unknown' => $row['unknown'], 'micro' => $row['micro'],
            'pounds' => pounds_text($row['micro'], (int)$row['scale'], (int)$row['under']),
            'all_pounds' => pounds_text($row['all_micro'], (int)$row['all_scale'], (int)$row['all_under']), 'held' => 0];
    }
    if ($s['pollutant'] !== null) {
        $held = run("SELECT i.facility_rn, COUNT(*) FROM $from WHERE $base AND m.status = 'review' GROUP BY i.facility_rn", $params);
        while ($row = $held->fetchArray(SQLITE3_NUM)) {
            if (isset($groups[$row[0]])) {
                $groups[$row[0]]['held'] = $row[1];
            } else {
                $groups[$row[0]] = ['rn' => $row[0], 'held' => $row[1]];  // all its amounts are withheld
            }
        }
    }
    // The old page's order: the amount (unknown last in either direction), led by the count for a count sort; then name, RN.
    $sign = $order === 'asc' ? 1 : -1;
    $byPounds = fn($a, $b) => $a['micro'] === null ? ($b['micro'] === null ? 0 : 1)
        : ($b['micro'] === null ? -1 : $sign * ($a['micro'] <=> $b['micro']));
    // A name is read from one of the facility's incidents, only for facilities that tie on the amount or count.
    $nameOf = $GLOBALS['db']->prepare('SELECT facility_name FROM incidents WHERE facility_rn = :rn LIMIT 1');
    $nameFor = function (string $rn) use (&$groups, $nameOf): string {
        if ($groups[$rn]['name'] === null) {
            $nameOf->bindValue(':rn', $rn, SQLITE3_TEXT);
            $groups[$rn]['name'] = $nameOf->execute()->fetchArray(SQLITE3_NUM)[0];
        }
        return $groups[$rn]['name'];
    };
    $listed = array_values(array_filter($groups, fn($g) => isset($g['incidents'])));
    $key = fn($a, $b) => ($sort === 'count' ? $sign * ($a['incidents'] <=> $b['incidents']) : 0) ?: $byPounds($a, $b);
    usort($listed, $key);
    // Equal amounts and counts are put in name order, but only for the first $need facilities: that is all that is shown.
    for ($start = 0; $start < min($need, count($listed));) {
        $end = $start + 1;
        while ($end < count($listed) && $key($listed[$start], $listed[$end]) === 0) {
            $end++;
        }
        if ($end - $start > 1) {
            $run = array_slice($listed, $start, $end - $start);
            usort($run, fn($a, $b) => strcmp(mb_strtolower($nameFor($a['rn'])), mb_strtolower($nameFor($b['rn'])))
                ?: strcmp($a['rn'], $b['rn']));
            array_splice($listed, $start, $end - $start, $run);
        }
        $start = $end;
    }
    return ['facilities' => $listed, 'held' => array_sum(array_column($groups, 'held')), 'name' => $nameFor];
}

/** The facilities order values the old page used, for the active_filters text. */
function old_order(string $view, string $sort, string $order): string
{
    $name = $view === 'facilities' && $sort === 'count' ? 'count' : ($sort === 'date' ? 'date' : 'mass');
    return $name . ($order === 'asc' ? '_asc' : '');
}

/** sort and order for a facilities or incident request, validated: 400 on anything else. */
function sort_order(array $get, string $view): array
{
    $sort = param($get, 'sort') === '' ? 'pounds' : param($get, 'sort');
    $order = param($get, 'order') === '' ? 'desc' : param($get, 'order');
    if (!in_array($sort, $view === 'facilities' ? ['count', 'pounds'] : ['date', 'pounds'], true)
        || !in_array($order, ['asc', 'desc'], true)) {
        fail(400, ($view === 'facilities' ? 'sort must be count or pounds' : 'sort must be date or pounds') . ' and order asc or desc');
    }
    return [$sort, $order];
}

/**
 * {"facilities":[{"rn","name","counties":[titles],"incidents":N,"pounds":text|null,"unknown":N}],"total":N,"held":N}
 * total is the number of facilities, held the incidents whose amount is under review.
 */
function facilities_response(array $get): never
{
    [$sort, $order] = sort_order($get, 'facilities');
    $offset = param($get, 'offset') === '' ? '0' : param($get, 'offset');
    $limit = param($get, 'limit') === '' ? '30' : param($get, 'limit');
    if (!preg_match('/^[0-9]{1,9}$/', $offset) || !preg_match('/^[0-9]{1,5}$/', $limit) || (int)$limit < 1 || (int)$limit > 10000) {
        fail(400, 'offset must be a whole number and limit 1 to 10000');
    }
    $began = hrtime(true);
    ['facilities' => $groups, 'held' => $held, 'name' => $name] = facility_groups($get, selection_sql($get), $sort, $order, (int)$offset + (int)$limit);
    $titles = [];  // a county's title, read from one of its incidents, for the counties on this page only
    $page = [];
    foreach (array_slice($groups, (int)$offset, (int)$limit) as $g) {
        foreach ($g['counties'] as $county) {
            $titles[$county] ??= run("SELECT json_extract(record, '$.county_title') FROM incidents WHERE county = :county LIMIT 1",
                                     [':county' => $county])->fetchArray(SQLITE3_NUM)[0];
        }
        $page[] = ['rn' => $g['rn'], 'name' => $name($g['rn']), 'counties' => array_map(fn($c) => $titles[$c], $g['counties']),
                   'incidents' => $g['incidents'], 'pounds' => $g['pounds'], 'unknown' => $g['unknown']];
    }
    $ms = (hrtime(true) - $began) / 1e6;
    versioned_headers('application/json; charset=utf-8', $ms);
    if (function_exists('ob_gzhandler')) {
        ob_start('ob_gzhandler');
    }
    echo json_encode(['facilities' => $page, 'total' => count($groups), 'held' => $held],
                     JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_LINE_TERMINATORS);
    exit;
}

/** One CSV cell as the old page's csvCell wrote it: formulas get a leading ', and every cell is double-quoted. */
function csv_cell(mixed $value): string
{
    $text = (string)($value ?? '');
    if (preg_match('/^[=+@\t\r]/', $text) || preg_match('/^-[^0-9]/s', $text)) {
        $text = "'" . $text;
    }
    return '"' . str_replace('"', '""', $text) . '"';
}

/**
 * Every row of the selection as CSV, with no paging, in the order the list would show: incidents, or with
 * view=facilities one row per facility. The old page built these columns in csvText().
 */
function csv_response(array $get): never
{
    $view = param($get, 'view') === 'facilities' ? 'facilities' : 'incidents';
    if (!in_array(param($get, 'view'), ['', 'incidents', 'facilities'], true)) {
        fail(400, 'view must be incidents or facilities');
    }
    [$sort, $order] = sort_order($get, $view);
    // Paging is not applied to a download, but a value that is sent must still be a valid one.
    if ((param($get, 'offset') !== '' && !preg_match('/^[0-9]{1,9}$/', param($get, 'offset')))
        || (param($get, 'limit') !== '' && (!preg_match('/^[0-9]{1,5}$/', param($get, 'limit'))
            || (int)param($get, 'limit') < 1 || (int)param($get, 'limit') > 10000))) {
        fail(400, 'offset must be a whole number and limit 1 to 10000');
    }
    $began = hrtime(true);
    $s = selection_sql($get);
    $label = $s['pollutant']['label'] ?? '';
    $meta = [$label === '' ? 'All pollutants' : $label, $GLOBALS['window']['start'], $GLOBALS['window']['end']];
    if (param($get, 'start') !== '') {
        $meta[1] = param($get, 'start');
    }
    if (param($get, 'end') !== '') {
        $meta[2] = param($get, 'end');
    }
    $meta[] = json_encode(['county' => param($get, 'county'), 'facility_rn' => param($get, 'facility'),
        'left_out' => param($get, 'left_out') === '1', 'pollutant' => $label, 'order' => old_order($view, $sort, $order),
        'search' => param($get, 'q'), 'view' => $view], JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_LINE_TERMINATORS | JSON_THROW_ON_ERROR);
    $meta[] = json_decode($GLOBALS['meta']['source_revision'], true);
    $meta[] = $GLOBALS['version'];

    $incidentCols = ['facility_rn', 'regulated_entity_name', 'owner_name', 'region', 'county', 'incident_id', 'event_start',
                     'event_end', 'event_type', 'report_type', 'incident_status', 'cause', 'total_pounds', 'tceq_url'];
    $tail = ['selected_pollutant', 'window_start', 'window_end', 'active_filters', 'source_revision', 'data_version'];
    $header = $view === 'facilities'
        ? ['facility_rn', 'facility_name', 'counties', 'distinct_incident_count', 'selected_estimated_lb', 'all_pollutant_pounds',
           'contributing_incident_ids', 'unknown_amounts_omitted', 'review_amounts_omitted', ...$tail]
        : ['selected_estimated_lb', ...$incidentCols, ...$tail, 'incident_file_source_record', 'master_source_records',
           'pollutant_source_records', 'filing_warnings'];

    // The first row is fetched before the headers go out, so the timing covers the query.
    if ($view === 'facilities') {
        ['facilities' => $groups, 'name' => $name] = facility_groups($get, $s, $sort, $order, PHP_INT_MAX);
        $ids = [];
        $result = run("SELECT i.facility_rn, i.incident_id FROM {$s['from']} WHERE {$s['rows']}"
                      . ' ORDER BY i.facility_rn, i.iso, i.incident_id', $s['params']);
        while ($row = $result->fetchArray(SQLITE3_NUM)) {
            $ids[$row[0]][] = $row[1];
        }
        $lines = (function () use ($groups, $name, $ids, $meta) {
            foreach ($groups as $g) {
                yield [$g['rn'], $name($g['rn']), implode(';', $g['counties']), $g['incidents'], $g['pounds'],
                       $g['all_pounds'], implode(';', $ids[$g['rn']] ?? []), $g['unknown'], $g['held'], ...$meta];
            }
        })();
    } else {
        $pollutant = $s['pollutant'] !== null;
        $direction = $order === 'asc' ? 'ASC' : 'DESC';
        $orderBy = ($sort === 'date' ? "i.iso $direction" : "{$s['micro']} $direction") . ", i.incident_id $direction";
        // The order is settled on the narrow indexed columns (the amount is the pollutant's, or the record's total); each
        // record is read once, in that order. LIMIT -1 (no limit)
        // keeps SQLite from merging the subquery into the join and dropping its order.
        $result = run("SELECT o.weight, o.sources, r.record FROM (SELECT i.incident_id AS id,"
                      . ($s['pollutant'] === null ? ' NULL AS weight, NULL' : ' m.pounds AS weight, m.source_rows')
                      . " AS sources FROM {$s['from']}"
                      . " WHERE {$s['rows']} ORDER BY $orderBy LIMIT -1) o JOIN incidents r ON r.incident_id = o.id", $s['params']);
        $lines = (function () use ($result, $incidentCols, $meta, $pollutant) {
            while ($row = $result->fetchArray(SQLITE3_NUM)) {
                $r = json_decode($row[2], true);
                yield [$row[0] ?? ($pollutant ? null : $r['total_pounds'] ?? null), ...array_map(fn($k) => $r[$k] ?? null, $incidentCols), ...$meta, $r['source_rows']['incidents'] ?? null,
                       implode(';', $r['source_rows']['master'] ?? []), implode(';', json_decode($row[1] ?? '[]', true)),
                       implode('; ', $r['filing_warnings'] ?? [])];
            }
        })();
    }
    $any = $lines->valid();
    $ms = (hrtime(true) - $began) / 1e6;
    $name = 'Texas-' . (param($get, 'facility') ?: 'statewide') . '-' . $view . '-'
        . ($label === '' ? 'all-pollutants' : str_replace(' ', '-', $label)) . '.csv';
    versioned_headers('text/csv; charset=utf-8', $ms);
    header('Content-Disposition: attachment; filename="' . preg_replace('/[^A-Za-z0-9._()+-]/', '-', $name) . '"');
    if (function_exists('ob_gzhandler')) {
        ob_start('ob_gzhandler', 65536);
    }
    echo "\xEF\xBB\xBF" . implode(',', array_map('csv_cell', $header));
    foreach ($any ? $lines : [] as $line) {
        echo "\r\n" . implode(',', array_map('csv_cell', $line));
    }
    exit;
}

/**
 * {"incidents":[record + "weight", ...],"total":N,"base":N,"held":N,"facility":{...}|null,"suggestions":[{"rn","name"}]}
 * total counts the incidents that can be listed, base the whole selection, held those whose amount is under review.
 */
function list_response(array $get): never
{
    check_version($get);
    if (param($get, 'format') === 'csv') {
        csv_response($get);
    }
    if (!in_array(param($get, 'format'), ['', 'csv'], true) || !in_array(param($get, 'view'), ['', 'incidents', 'facilities'], true)) {
        fail(400, 'view must be incidents or facilities and format csv');
    }
    if (param($get, 'view') === 'facilities') {
        facilities_response($get);
    }
    $sort = param($get, 'sort') === '' ? 'pounds' : param($get, 'sort');
    $order = param($get, 'order') === '' ? 'desc' : param($get, 'order');
    $offset = param($get, 'offset') === '' ? '0' : param($get, 'offset');
    $limit = param($get, 'limit') === '' ? '30' : param($get, 'limit');
    if (!in_array($sort, ['date', 'pounds'], true) || !in_array($order, ['asc', 'desc'], true)) {
        fail(400, 'sort must be date or pounds and order asc or desc');
    }
    if (!preg_match('/^[0-9]{1,9}$/', $offset) || !preg_match('/^[0-9]{1,3}$/', $limit)
        || (int)$limit < 1 || (int)$limit > 200) {
        fail(400, 'offset must be a whole number and limit 1 to 200');
    }
    $began = hrtime(true);
    $s = selection_sql($get);
    $params = $s['params'];

    // Unknown amounts are NULL, which SQLite sorts smallest: last when descending, first when ascending.
    $direction = $order === 'asc' ? 'ASC' : 'DESC';
    $orderBy = ($sort === 'date' ? "i.iso $direction" : "{$s['micro']} $direction") . ", i.incident_id $direction";
    $counts = $s['pollutant'] === null ? 'COUNT(*), COUNT(*), 0'
        : "COUNT(*), COUNT(m.pounds), COUNT(CASE WHEN m.status = 'review' THEN 1 END)";
    $page = [':limit' => (int)$limit, ':offset' => (int)$offset];
    $suggest = isset($params[':q']) && param($get, 'facility') === '';
    if (isset($params[':q'])) {
        // A search tests search_text on every incident in the range, so it is done once: the matching rows go into a
        // temporary table in memory (the database file stays read-only), and the counts, the page's IDs and the
        // suggestions all come from it. It is aliased i, so the rules read the same. A MATERIALIZED CTE would say
        // this in one statement, but SQLite 3.37 still ran it once per subquery. "eligible IN (0, 1)" matches every
        // row and lets the search index seek the date range.
        $GLOBALS['db']->exec('PRAGMA temp_store = MEMORY');
        run('CREATE TEMP TABLE hits AS SELECT i.incident_id, i.eligible, i.iso, i.total_micro, i.facility_rn,'
            . " i.facility_name FROM incidents i WHERE i.eligible IN (0, 1) AND {$s['geo']}", $params);
        $one = run("SELECT (SELECT json_array($counts) FROM temp.hits i {$s['join']} WHERE {$s['rule']}),"
                   . " (SELECT json_group_array(id) FROM (SELECT i.incident_id AS id FROM temp.hits i {$s['join']}"
                   . " WHERE {$s['rule']} AND {$s['has_amount']} ORDER BY $orderBy LIMIT :limit OFFSET :offset)),"
                   // Each facility's name from its first incident in the range, like the page's facility list.
                   . ($suggest ? " (SELECT json_group_array(json_array(rn, name)) FROM (SELECT rn, name FROM ("
                       . 'SELECT i.facility_rn AS rn, i.facility_name AS name,'
                       . ' ROW_NUMBER() OVER (PARTITION BY i.facility_rn ORDER BY i.iso, i.incident_id) AS n'
                       . ' FROM temp.hits i) WHERE n = 1 ORDER BY name, rn LIMIT 6))' : " '[]'"),
                   $params + $page)->fetchArray(SQLITE3_NUM);
        [$base, $total, $held] = json_decode($one[0], true);
        $ids = $one[1];
        $named = json_decode($one[2], true);
    } else {
        [$base, $total, $held] = array_map('intval', run("SELECT $counts FROM {$s['from']} WHERE {$s['where']}", $params)
            ->fetchArray(SQLITE3_NUM));
        // The page's IDs come from an index; only those rows' records are read below.
        $ids = run("SELECT json_group_array(id) FROM (SELECT i.incident_id AS id FROM {$s['from']} WHERE {$s['rows']}"
                   . " ORDER BY $orderBy LIMIT :limit OFFSET :offset)", $params + $page)->fetchArray(SQLITE3_NUM)[0];
        $named = [];
    }
    $rows = run("SELECT json_set({$s['record']}, '$.weight', {$s['weight']}) FROM {$s['from']}"
                . " WHERE i.incident_id IN (SELECT value FROM json_each(:ids)) ORDER BY $orderBy",
                $params + [':ids' => $ids]);
    $incidents = [];
    while ($row = $rows->fetchArray(SQLITE3_NUM)) {
        $incidents[] = $row[0];
    }
    $suggestions = [];
    foreach ($named as [$rn, $name]) {
        $suggestions[] = ['rn' => $rn, 'name' => $name];
    }

    // The facility's titles come from its first incident in the date range, as the old page took them.
    $facility = null;
    if (param($get, 'facility') !== '') {
        $found = run("SELECT facility_rn, json_extract(record, '$.facility_title'), json_extract(record, '$.county_title'),"
                     . " json_extract(record, '$.area_title') FROM incidents WHERE facility_rn = :facility"
                     . ' ORDER BY (iso >= :start AND iso < :before) DESC, iso, incident_id LIMIT 1', $params)
            ->fetchArray(SQLITE3_NUM);
        if ($found !== false) {
            $facility = ['rn' => $found[0], 'facility_title' => $found[1], 'county_title' => $found[2],
                         'area_title' => $found[3]];
        }
    }

    $ms = (hrtime(true) - $began) / 1e6;

    $flags = JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE;
    header('Content-Type: application/json; charset=utf-8');
    // The response is fixed for a given v, so browsers and caches may keep it for a year.
    header('Cache-Control: public, max-age=31536000');
    header('Server-Timing: db;dur=' . number_format($ms, 1, '.', ''));
    if (function_exists('ob_gzhandler')) {
        ob_start('ob_gzhandler');
    }
    echo '{"incidents":[' . implode(',', $incidents) . '],"total":' . $total . ',"base":' . $base . ',"held":' . $held
        . ',"facility":' . json_encode($facility, $flags) . ',"suggestions":' . json_encode($suggestions, $flags) . '}';
    exit;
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

// The list endpoint: chosen by v, the data version the page was built with. A list parameter without v is an
// old page or a typo, so it fails rather than falling through to the old endpoints.
const LIST_ONLY = ['v', 'county', 'facility', 'q', 'left_out', 'sort', 'order', 'offset', 'limit', 'view', 'format'];
foreach (LIST_ONLY as $name) {
    if (isset($_GET[$name])) {
        list_response($_GET);
    }
}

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
