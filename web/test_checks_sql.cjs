const {test} = require('node:test')
const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const {PGlite} = require('@electric-sql/pglite')

const source = readFileSync(__dirname + '/util/checks.py', 'utf8')
const query = source.split('def overview(')[1].split('"""')[1]
let index = 0
const sql = query.replace(/%s/g, () => '$' + ++index).replace('WITH events AS', `WITH
    user_info AS (SELECT id, 'P' || id AS username, id = 20 AS is_admin FROM generate_series(1,20) id),
    log_flag AS (SELECT 11 AS user_id, now() - interval '1 minute' AS submit_time),
    check_event AS (
        SELECT $1::timestamp AS contest, user_id, user_id || sid AS session_id,
            'poll' AS kind, now() - age * interval '1 second' AS created,
            CASE WHEN ok IS NOT NULL THEN now() - age * interval '1 second' END AS received,
            ok IS NOT NULL AS heartbeat, fp AS fingerprint, ip::inet AS ip, use_ip AS check_ip,
            CASE WHEN ok IS NOT NULL THEN ARRAY['response', CASE WHEN ok THEN 'response' ELSE 'failed' END, 'timeout'] END AS probes
        FROM jsonb_to_recordset($7::jsonb) AS x(user_id int, sid text, age int, ok boolean, fp text, ip text, use_ip boolean)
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
    poll(7,[180])
    poll(8,[181])
    poll(9,[100], 'a', {fp:'abc',ip:'10.0.0.1',use_ip:true})
    poll(9,[40], 'a', {fp:'def',ip:'10.0.0.2',use_ip:true})
    poll(10,[120], 'a', {fp:'abc',ip:'10.0.0.1',use_ip:false})
    poll(10,[60], 'a', {ip:'10.0.0.2',use_ip:true})
    poll(12,[70])
    poll(12,[10], 'b')
    poll(20,[1])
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
        ['180s inclusive', rows[7].unknown, false],
        ['181s stale', rows[8].unknown, true],
        ['shared device', rows[9].shared && rows[10].shared, true],
        ['device change', rows[9].multiple, true],
        ['ip change', rows[9].changed, true],
        ['ip disabled', rows[10].changed, false],
        ['submission without heartbeat', rows[11].unknown, true],
        ['submission count without environment log', Number(rows[11].submissions), 1],
        ['different sessions cannot form a network streak', !!rows[12].network, false],
        ['admin excluded', rows[20], undefined],
        ['heartbeat disabled', off[8].unknown, false],
        ['post-contest keeps submission without heartbeat', ended[11].unknown, true],
        ['post-contest clears stale heartbeat after end', ended[8].unknown, false],
        ['unset end time counts submissions', Number(open[11].submissions), 1]
    ]) await t.test(name, () => assert.equal(actual, expected))
})
