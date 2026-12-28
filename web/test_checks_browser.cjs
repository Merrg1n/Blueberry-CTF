const {test} = require('node:test')
const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const vm = require('node:vm')

const script = new vm.Script(readFileSync(__dirname + '/static/js/checks.js', 'utf8'))
const waitForAbort = signal => new Promise((_, reject) => signal.addEventListener('abort', reject))

const {createHash} = require('node:crypto')
const sites = ['a', 'b', 'c'].map(name => ({
    url: 'https://' + name + '.example/icon.png',
    integrity: 'sha256-' + createHash('sha256').update(name).digest('base64')
}))

function tab(t, next, hidden = false, probe) {
    t.mock.timers.enable({apis:['setTimeout','Date'], now:10000})
    const calls = {tasks:0, reports:[], sites:[]}
    const window = {addEventListener(event, fn) { this[event] = fn }}
    const document = {
        hidden, currentScript:{dataset:{session:'one',api:'/next',fp:'/fp',delay:'0'}},
        addEventListener(event, fn) { this[event] = fn }
    }
    const fetch = async (url, init) => {
        if (url === '/next') return next(++calls.tasks, init.signal)
        if (url === '/report') {
            calls.reportInit = init
            calls.reports.push(JSON.parse(init.body))
            return {status:204}
        }
        calls.sites.push({url, init})
        if (probe) return probe(calls.sites.length, init)
        if (url.startsWith(sites[1].url)) throw Error()
        if (url.startsWith(sites[2].url)) return waitForAbort(init.signal)
        return {status:200}
    }
    script.runInNewContext({document, window, fetch, setTimeout, clearTimeout, Date, AbortController, Request})
    calls.advance = async ms => {
        t.mock.timers.tick(ms)
        await new Promise(resolve => setImmediate(resolve))
    }
    calls.hide = () => {
        document.hidden = true
        document.visibilitychange()
    }
    calls.leave = () => window.pagehide()
    calls.show = () => {
        document.hidden = false
        document.visibilitychange()
    }
    return calls
}

const task = (...options) => ({ok:true, status:200, json:async () => ({round:1, options, sites})})

test('background tab resumes once even on duplicate visibility events', async t => {
    const c = tab(t, () => task('heartbeat'), true)
    await c.advance(70000)
    assert.equal(c.tasks, 0)
    c.show()
    c.show()
    await c.advance(0)
    assert.deepEqual(c.reports,[{round:1}])
    assert.equal(c.sites.length,0)
})

test('a second tab without a task never probes', async t => {
    const c = tab(t, () => ({status:200, ok:true, json:async () => ({})}))
    await c.advance(0)
    assert.equal(c.tasks,1)
    assert.deepEqual(c.sites,[])
    assert.deepEqual(c.reports,[])
})

test('fingerprint failure and partial outage do not suppress heartbeat', async t => {
    const c = tab(t, () => task('network','fingerprint','heartbeat'))
    await c.advance(0)
    await c.advance(2999)
    assert.equal(c.reports.length,0)
    await c.advance(1)
    assert.deepEqual(c.reports,[{round:1, fingerprint:null, probes:['verified','failed','timeout']}])
    c.sites.forEach(({url, init}, i) => {
        const target = new URL(url)
        assert.equal(target.origin + target.pathname, sites[i].url)
        assert.ok(target.searchParams.get('check'))
        assert.equal(init.mode, 'cors')
        assert.equal(init.redirect, 'error')
        assert.equal(init.integrity, sites[i].integrity)
        assert.equal(init.credentials, 'omit')
        assert.equal(init.referrerPolicy, 'no-referrer')
        assert.equal(init.cache, 'no-store')
    })
    await c.advance(65000)
    assert.notEqual(c.sites[0].url, c.sites[3].url)
})

test('only direct HTTP 200 responses count', async t => {
    const results = [{status:200}, {status:403}, {status:200, redirected:true},
                     {status:204}, {type:'opaque',status:0}, {status:404}]
    const c = tab(t, () => task('network'), false, i => results[i-1])
    await c.advance(0)
    await c.advance(65000)
    assert.deepEqual(c.reports.map(r => r.probes), [['verified','failed','failed'],['failed','failed','failed']])
})

test('fetch integrity rejects a 200 portal page and a different site’s bytes', async t => {
    const bodies = ['a', '<html>gateway</html>', 'a']
    const c = tab(t, () => task('network','heartbeat'), false,
                  (i, init) => fetch('data:text/plain,' + encodeURIComponent(bodies[i-1]), init))
    await c.advance(0)
    assert.deepEqual(c.reports, [{round:1, probes:['verified','failed','failed']}])
})

test('hiding during a probe sends one authenticated partial heartbeat', async t => {
    const c = tab(t, () => task('network','heartbeat'))
    await c.advance(0)
    c.hide()
    c.leave()
    assert.deepEqual(c.reports,[{round:1, probes:['verified','failed','interrupted']}])
    assert.equal(c.reportInit.keepalive,true)
    assert.equal(c.reportInit.headers['X-Check'],'one')
    await c.advance(70000)
    assert.equal(c.tasks,1)
    assert.equal(c.reports.length,1)
    c.show()
    await c.advance(0)
    assert.equal(c.tasks,2)
})

test('pagehide alone flushes a pending heartbeat once', async t => {
    const c = tab(t, () => task('network','heartbeat'))
    await c.advance(0)
    c.leave()
    assert.equal(c.reports.length,1)
    await c.advance(3000)
    assert.equal(c.reports.length,1)
})

test('a task arriving while hidden does not start probes', async t => {
    let deliver
    const c = tab(t, () => new Promise(resolve => { deliver = resolve }))
    await c.advance(0)
    c.hide()
    deliver(task('network','heartbeat'))
    await c.advance(0)
    assert.equal(c.sites.length,0)
    assert.deepEqual(c.reports,[{round:1, probes:['interrupted','interrupted','interrupted']}])
})

test('stopped or expired session never contacts external sites', async t => {
    const c = tab(t, () => ({status:204}))
    await c.advance(0)
    c.show()
    await c.advance(70000)
    assert.equal(c.tasks,1)
    assert.equal(c.sites.length,0)
})

test('platform disconnect retries without probing', async t => {
    const c = tab(t, (n, signal) => n === 1 ? waitForAbort(signal) : task('heartbeat'))
    await c.advance(0)
    await c.advance(8000)
    await c.advance(65000)
    assert.deepEqual(c.reports,[{round:1}])
    assert.equal(c.sites.length,0)
})

test('stalled task body times out and next heartbeat recovers', async t => {
    const c = tab(t, (n, signal) => n === 1 ? {ok:true, status:200, json:() => waitForAbort(signal)} : task('heartbeat'))
    await c.advance(0)
    await c.advance(8000)
    await c.advance(65000)
    assert.deepEqual(c.reports,[{round:1}])
})

test('cooldown wait reschedules within remaining interval', async t => {
    const c = tab(t, n => n === 1 ? {ok:true, status:200, json:async () => ({wait:15000})} : task('heartbeat'))
    await c.advance(0)
    assert.equal(c.reports.length, 0)
    await c.advance(25000)
    assert.deepEqual(c.reports,[{round:1}])
})
