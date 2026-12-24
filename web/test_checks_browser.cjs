const {test} = require('node:test')
const assert = require('node:assert/strict')
const {readFileSync} = require('node:fs')
const vm = require('node:vm')

const script = new vm.Script(readFileSync(__dirname + '/static/js/checks.js', 'utf8'))
const waitForAbort = signal => new Promise((_, reject) => signal.addEventListener('abort', reject))

function tab(t, next, hidden = false) {
    t.mock.timers.enable({apis:['setTimeout','Date'], now:10000})
    const calls = {tasks:0, reports:[], sites:[]}
    const document = {
        hidden, currentScript:{dataset:{session:'one',api:'/next',fp:'/fp',delay:'0'}},
        addEventListener(event, fn) { this[event] = fn }
    }
    const fetch = async (url, init) => {
        if (url === '/next') return next(++calls.tasks, init.signal)
        if (url === '/report') {
            calls.reports.push(JSON.parse(init.body))
            return {status:204}
        }
        calls.sites.push(url)
        if (url.includes('qq.com')) throw Error()
        if (url.includes('jd.com')) return waitForAbort(init.signal)
        return {type:'opaque'}
    }
    script.runInNewContext({document, window:{}, fetch, setTimeout, clearTimeout, Date, AbortController})
    calls.advance = async ms => {
        t.mock.timers.tick(ms)
        await new Promise(resolve => setImmediate(resolve))
    }
    calls.show = () => {
        document.hidden = false
        document.visibilitychange()
    }
    return calls
}

const task = (...options) => ({ok:true, status:200, json:async () => ({round:1, options})})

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
    assert.deepEqual(c.reports,[{round:1, fingerprint:null, probes:['response','failed','timeout']}])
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
