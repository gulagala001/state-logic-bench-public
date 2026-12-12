# A2 — A failed cache refresh makes saved responses disappear

Our application opens the same Undici cache name twice: one handle serves reads
and the other refreshes the cache. If a refresh rejects, the read handle can no
longer find responses that were there before the refresh. Opening the name again
doesn't bring them back, even though the refresh handle can still read them.
After that, a successful `put` through one handle may not be visible to the other.

To reproduce with Undici's exported `caches` and `Response`, use a fresh cache
name and two URLs on a server that returns HTTP 200 for both:

```js
const reader = await caches.open('pages')
const refresher = await caches.open('pages')
await reader.put(savedUrl, new Response('last good version'))
try {
  await refresher.addAll([savedUrl, newUrl, savedUrl])
} catch (error) {
  if (error.name !== 'InvalidStateError') throw error
}
console.log(await reader.match(savedUrl)) // unexpectedly undefined
```

The refresh should still reject. Both handles and any later `caches.open('pages')`
should still return the last good response for `savedUrl` and no response for
`newUrl`. Later successful writes should be visible through every handle for that
name. Please fix the behavior without changing successful refreshes.
