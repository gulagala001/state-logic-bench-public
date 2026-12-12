import { createContext, useContext, useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import { BUNDLED_ACTIVE_RESULTS } from './activeResults'
import type { ActiveResults } from './activeResults'

const endpoint = '/__slb/active-results'
const ActiveResultsContext = createContext(BUNDLED_ACTIVE_RESULTS)

export const useActiveResults = () => useContext(ActiveResultsContext)

export function ActiveResultsProvider({ children }: { children: ReactNode }) {
  const [results, setResults] = useState(BUNDLED_ACTIVE_RESULTS)
  useEffect(() => {
    if (!import.meta.env.DEV) return
    const abort = new AbortController()
    let events: EventSource | undefined
    function accept(next: ActiveResults) {
      if (!abort.signal.aborted && next?.snapshotSha256 === BUNDLED_ACTIVE_RESULTS.snapshotSha256
          && next.models && typeof next.models === 'object' && !Array.isArray(next.models)) {
        setResults(next)
      }
    }
    async function connect() {
      // A static build also works without the local live endpoint.
      const response = await fetch(endpoint, { signal: abort.signal, cache: 'no-store' })
      if (!response.ok || !response.headers.get('Content-Type')?.includes('application/json')) return
      accept(await response.json())
      if (abort.signal.aborted || typeof EventSource === 'undefined') return
      events = new EventSource(endpoint)
      events.onmessage = (event) => {
        try { accept(JSON.parse(event.data)) } catch { /* retain the last valid data */ }
      }
    }
    void connect().catch(() => { /* the bundled snapshot remains available */ })
    return () => {
      abort.abort()
      events?.close()
    }
  }, [])
  return <ActiveResultsContext.Provider value={results}>{children}</ActiveResultsContext.Provider>
}
