(() => {
    const {session, api, fp, delay} = document.currentScript.dataset
    const sites = ['www.baidu.com', 'www.qq.com', 'www.jd.com']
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

    async function probe(site) {
        const controller = new AbortController()
        const limit = setTimeout(() => controller.abort(), 3000)
        try {
            await fetch('https://' + site + '/favicon.ico?check=1', {
                mode: 'no-cors', cache: 'no-store', credentials: 'omit',
                referrerPolicy: 'no-referrer', signal: controller.signal
            })
            return 'response'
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
                body: JSON.stringify(data), signal: controller.signal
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
            const {round, options, wait} = await post('next', {})
            if (!round) {
                if (typeof wait === 'number') due = Date.now() + Math.max(1000, wait) + Math.random() * 10000
                return
            }
            const [id, probes] = await Promise.all([
                options.includes('fingerprint') ? Promise.race([
                    fingerprint().catch(() => null),
                    new Promise(resolve => setTimeout(() => resolve(null), 6000))
                ]) : undefined,
                options.includes('network') ? Promise.all(sites.map(probe)) : undefined
            ])
            await post('report', {round, fingerprint: id, probes})
        } catch {
            return
        } finally {
            busy = false
            schedule()
        }
    }

    document.addEventListener('visibilitychange', schedule)
    schedule()
})()
