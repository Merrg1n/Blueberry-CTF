const {test} = require('node:test')
const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const {PGlite} = require('@electric-sql/pglite')

const source = readFileSync(__dirname + '/util/checks.py', 'utf8')
const query = source.split('def overview(')[1].split('"""')[1]
let index = 0
const sql = query.replace(/%s/g, () => '$' + ++index).replace('WITH events AS', `WITH
    user_info AS (SELECT id, 'P' || id AS username, id = 20 AS is_admin FROM generate_series(1,30) id),
    log_flag AS (SELECT 11 AS user_id, now() - interval '1 minute' AS submit_time
        UNION ALL SELECT 25, now() - interval '29 seconds'),
    check_event AS (
        SELECT $1::timestamp AS contest, user_id, user_id || sid AS session_id,
            'poll' AS kind, now() - age * interval '1 second' AS created,
            CASE WHEN ok IS NOT NULL THEN now() - age * interval '1 second' END AS received,
            coalesce(hb,true) AS heartbeat, fp AS fingerprint, ip::inet AS ip, use_ip AS check_ip,
            CASE WHEN ok IS NOT NULL THEN coalesce(results,
                ARRAY['a.example verified', CASE WHEN ok THEN 'b.example verified' ELSE 'b.example failed' END, 'c.example timeout']) END AS probes
        FROM jsonb_to_recordset($7::jsonb) AS x(user_id int, sid text, age int, ok boolean, fp text, ip text, use_ip boolean, hb boolean, results text[])
    ), events AS`)

test('contest alerts', async t => {
    const db = new PGlite()
    t.after(() => db.close())
    const samples = []
    function poll(user_id, ages, sid = 'a', details = {}) {
        for (const age of ages) samples.push({user_id, sid, age, ok:true, ...details})
    }
    poll(1,[100,10])
    poll(2,[101,10])
    poll(3,[120,60], 'a', {ok:false})
    poll(4,[120])
    poll(4,[60], 'a', {ok:null})
    poll(4,[0])
    poll(5,[120,60])
    poll(5,[110,50], 'b')
    poll(6,[110,60])
    poll(6,[59,9], 'b')
    poll(7,[360])
    poll(8,[361])
    poll(9,[100], 'a', {fp:'abc',ip:'10.0.0.1',use_ip:true})
    poll(9,[40], 'a', {fp:'def',ip:'10.0.0.2',use_ip:true})
    poll(10,[120], 'a', {fp:'abc',ip:'10.0.0.1',use_ip:false})
    poll(10,[60], 'a', {ip:'10.0.0.2',use_ip:true})
    poll(12,[70])
    poll(12,[10], 'b')
    poll(13,[100,40], 'a', {results:['a.example failed','b.example interrupted','c.example timeout']})
    poll(14,[100,40], 'a', {results:['response','response','response']})
    poll(15,[90,30], 'a', {ok:null})
    poll(16,[89,29], 'a', {ok:null})
    poll(17,[180,120], 'a', {ok:null})
    poll(17,[60])
    poll(18,[130,39], 'a', {ok:null})
    poll(19,[60], 'a', {ok:null})
    poll(20,[1])
    poll(21,[100], 'a', {ok:null})
    poll(21,[40], 'b', {ok:null})
    poll(22,[100,40], 'a', {ok:null, hb:false})
    poll(23,[430,370], 'a', {ok:null})
    poll(24,[150,90,30], 'a', {ok:null})
    poll(26,[100], 'a', {results:['a.example 204','b.example 204','c.example timeout']})
    poll(26,[40])
    poll(27,[120,60], 'a', {ok:null})
    poll(27,[0], 'a', {ok:null})
    poll(28,[100], 'a', {results:['a.example verified','b.example verified','c.example interrupted']})
    poll(28,[40], 'a', {results:['a.example failed','b.example verified','c.example verified']})
    poll(29,[160,40])
    poll(29,[100], 'a', {ok:false})
    poll(30,[30])
    const run = async (enabled, live = enabled, end = '2100-01-01') => {
        const {rows} = await db.query(sql, ['2000-01-01','2000-01-01',end,enabled,enabled,live,JSON.stringify(samples)])
        return Object.fromEntries(rows.map(row => [row.user_id, row]))
    }
    const rows = await run(true)
    const off = await run(false)
    const ended = await run(true, false)
    const open = await run(true, true, null)
    for (const [name, actual, expected] of [
        ['90s qualifies', !!rows[1].network, true],
        ['91s breaks the streak', !!rows[2].network, false],
        ['one responding site', !!rows[3].network, false],
        ['missing round', !!rows[4].network, false],
        ['two active sessions', !!rows[5].parallel, true],
        ['sequential browser switch', !!rows[6].parallel, false],
        ['360s inclusive', rows[7].paused, false],
        ['361s without polling is informational', rows[8].paused, true],
        ['inactivity alone does not trigger an alert', rows[8].unknown || rows[8].missed, false],
        ['shared device', rows[9].shared && rows[10].shared, true],
        ['device change', rows[9].multiple, true],
        ['ip change', rows[9].changed, true],
        ['ip disabled', rows[10].changed, false],
        ['submission without heartbeat', rows[11].unknown, true],
        ['submission count without environment log', Number(rows[11].submissions), 1],
        ['different sessions cannot form a network streak', !!rows[12].network, false],
        ['no verified resources', !!rows[13].network, false],
        ['generic responses do not count', !!rows[14].network, false],
        ['two unanswered rounds, 30s inclusive', rows[15].missed, true],
        ['29s is still pending', rows[16].missed, false],
        ['heartbeat clears missed reports', rows[17].missed, false],
        ['91s gap breaks missed streak', rows[18].missed, false],
        ['one unanswered round', rows[19].missed || rows[19].unknown, false],
        ['admin excluded', rows[20], undefined],
        ['missed reports must be in one session', rows[21].missed, false],
        ['rounds without heartbeat requests ignored', rows[22].missed, false],
        ['old missed reports become inactivity', rows[23].paused && !rows[23].missed, true],
        ['three missed reports', rows[24].missed, true],
        ['first submission grace period', rows[25].unknown, false],
        ['HTTP 204 cannot start a streak', !!rows[26].network, false],
        ['any two verified per round qualify', !!rows[28].network, true],
        ['a single verified site breaks the streak', !!rows[29].network, false],
        ['one successful round alone', !!rows[30].network, false],
        ['a pending round does not clear prior misses', rows[27].missed, true],
        ['heartbeat off clears all heartbeat labels', off[8].paused || off[15].missed || !!off[11], false],
        ['post-contest clears live labels', ended[8].paused || ended[15].missed, false],
        ['heartbeat disabled', off[8].unknown, false],
        ['post-contest keeps submission without heartbeat', ended[11].unknown, true],
        ['post-contest clears stale heartbeat after end', ended[8].unknown, false],
        ['unset end time counts submissions', Number(open[11].submissions), 1]
    ]) await t.test(name, () => assert.equal(actual, expected))
})
