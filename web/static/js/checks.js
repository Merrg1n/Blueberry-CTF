(() => {
    const {session, api, fp, delay} = document.currentScript.dataset
    let pending
    let visitor
    let timer
    let busy = false
    let due = Date.now() + Number(delay)

    async function fingerprint() {
        if (visitor) return visitor
        if (!window.FingerprintJS) {
            await new Promise((resolve, reject) => {
                const script = document.createElement('script')
                script.src = fp
                script.onload = resolve
                script.onerror = reject
                document.head.append(script)
            })
        }
        const agent = await window.FingerprintJS.load({monitoring: false})
        visitor = (await agent.get()).visitorId
        return visitor
    }

    async function probe({url, integrity}) {
        if (!('integrity' in Request.prototype)) return 'failed'
        const controller = new AbortController()
        const limit = setTimeout(() => controller.abort(), 3000)
        try {
            const response = await fetch(url + '?check=' + Math.random().toString(36).slice(2), {
                mode: 'cors', integrity, redirect: 'error', cache: 'no-store', credentials: 'omit',
                referrerPolicy: 'no-referrer', signal: controller.signal
            })
            return response.status === 200 && !response.redirected ? 'verified' : 'failed'
        } catch {
            return controller.signal.aborted ? 'timeout' : 'failed'
        } finally {
            clearTimeout(limit)
        }
    }

    async function post(action, data) {
        const controller = new AbortController()
        const limit = setTimeout(() => controller.abort(), 8000)
        try {
            const response = await fetch(api.replace(/next$/, action), {
                method: 'POST', mode: 'same-origin', cache: 'no-store',
                headers: {'Content-Type': 'application/json', 'X-Check': session},
                body: JSON.stringify(data), signal: controller.signal, keepalive: action === 'report'
            })
            if (response.redirected || response.status === 403 || (action === 'next' && response.status === 204)) {
                due = Infinity
                return {}
            }
            if (action === 'next' && response.ok) return await response.json()
            return {}
        } finally {
            clearTimeout(limit)
        }
    }

    function flush() {
        if (!pending) return
        const report = pending
        pending = null
        post('report', report).catch(() => {})
    }

    function schedule() {
        clearTimeout(timer)
        if (!busy && !document.hidden && Number.isFinite(due)) {
            timer = setTimeout(poll, Math.min(2147483647, Math.max(0, due - Date.now())))
        }
    }

    async function poll() {
        if (document.hidden || busy || Date.now() < due) return schedule()
        busy = true
        due = Date.now() + 55000 + Math.random() * 10000
        try {
            const {round, options, wait, sites} = await post('next', {})
            if (!round) {
                if (typeof wait === 'number') due = Date.now() + Math.max(1000, wait) + Math.random() * 10000
                return
            }
            const report = {round}
            if (options.includes('network')) report.probes = sites.map(() => 'interrupted')
            if (document.hidden) return await post('report', report)
            if (options.includes('heartbeat')) pending = report
            const work = []
            if (options.includes('fingerprint')) {
                work.push(Promise.race([
                    fingerprint().catch(() => null),
                    new Promise(resolve => setTimeout(() => resolve(null), 6000))
                ]).then(id => { report.fingerprint = id }))
            }
            if (report.probes) {
                sites.forEach((site, i) => {
                    work.push(probe(site).then(result => { report.probes[i] = result }))
                })
            }
            await Promise.all(work)
            if (options.includes('heartbeat') && !pending) return
            pending = null
            await post('report', report)
        } catch {
            return
        } finally {
            busy = false
            schedule()
        }
    }

    document.addEventListener('visibilitychange', () => {
        if (document.hidden) flush()
        schedule()
    })
    window.addEventListener('pagehide', flush)
    schedule()
})()
