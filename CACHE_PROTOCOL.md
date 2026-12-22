# Relevance cache write coordination

The committed cache remains UTF-8 JSON in the existing shape:

```json
{"version": 1, "entries": {"cache-key": {"decision": "yes"}}}
```

No cache-key, prompt-version, or record-format migration is required. Each
instance tracks the records it has changed. A flush rereads the latest file,
merges **only those dirty records**, and atomically replaces the JSON file.
For conflicting keys, the last serialized flush wins. An old clean snapshot
never overwrites a newer record or resurrects records after the file is cleared.
A failed flush retains unsaved records so the same instance can retry.

In this checkout, a relative cache path uses the working directory where
you constructed the cache. Changing directories before a read or flush
does not move the file. Create a new cache when switching projects. If
multiple processes share a cache, give them the same absolute path and
reserve the adjacent `.lock` directory for their claims.

## OpenAI Decisions predicates

The opt-in predicate request uses prompt version `openai-decisions-v1`,
model `gpt-6-luna`, zero output budget and an empty reasoning effort.
Valid records include a numeric `probability` from 0 through 1. Both runtimes
derive the decision from that probability and the current threshold on every
read. Invalid or missing probabilities are cache misses. Changing only the
threshold does not require calling the provider again.

## Reasoning effort

Both filters and their cache key helpers choose `none` for
`tencent/hy4-flash`, `xiaomi/mimo-v2.6-flash` and `xiaomi/mimo-v2.6-pro`. Other model IDs use
`low`. An explicit string overrides that choice. To omit the parameter,
pass `reasoningEffort: null` in JavaScript or `reasoning_effort=None` in
Python. For the Python key helper the keyword is `effort`.

The key includes the effort actually sent. The literal string `none` has
a different key from an omitted parameter, encoded as an empty field.
When a provider rejects an effort and a retry without it succeeds, the
empty-effort record also carries `rejected_effort` with the original value.
Lookups prefer the requested key and reuse a fallback only for that same
rejected setting. Older empty-effort records still match explicit omission.
This keeps a prior omission from silently overriding a later choice.

## Shared Node/Python protocol

Updated Node and Python writers coordinate through `<absolute-cache-path>.lock/`
on a local filesystem. It is a persistent directory, usually empty when idle.
It must not be deleted while writers are active. Memory-only/browser caches do
not access the filesystem or acquire claims.

Each contender uses a new random 32-character lowercase hexadecimal token and
atomically publishes `<token>.json` with these fields:

```json
{"version": 1, "hostname": "host", "pid_scope": "linux:pid:[123]", "pid": 1234, "token": "0123456789abcdef0123456789abcdef", "ticket": 0}
```

`ticket: 0` announces that the contender is choosing. It then publishes one more
than the greatest visible ticket and waits until no contender is still choosing
and no `(ticket, token)` pair sorts before its own. This is the bakery-lock
algorithm; tokens break ties identically in both languages. JSON is published
through `.<token>.tmp` followed by atomic rename, so readers never observe a
half-written claim. Ticket/PID values must be positive safe integers (ticket 0
is the sole choosing exception), tokens must match filenames, and every owner
field must be well formed.

A writer removes only its own unique claim on completion or error. It never
removes the shared directory. A claim left by a crashed process can be removed
only on POSIX, when its hostname and PID scope match the current process and a
process probe proves its PID no longer exists. Windows and other unsupported
platforms never signal an owner or automatically reclaim its claim; an
abandoned claim there requires manual inspection/removal after owners stop. Linux scope identifies `/proc/self/ns/pid`
so another container's live PID cannot be mistaken for a dead local process.
Other platforms use their platform identifier. Missing namespace information,
permission-denied probes, foreign owners and malformed records are not evidence
of death and are never automatically stolen. Unique filenames avoid the race
where two stale-lock reapers accidentally remove a replacement owner's lock.

Lock acquisition waits at most two seconds (apart from filesystem call latency).
Contention or an unidentifiable abandoned claim then fails the cache flush:
Node rejects `flush()`; Python logs a warning, retaining its existing API contract.
`filterRelevant`/`filter_relevant` already log cache failures and continue the
classification result. Unknown/foreign abandoned records require an operator to
inspect them; remove them only after establishing that their owners have stopped.
Temporary files left by a killed process do not block later claims.

## Compatibility limits

Coordination requires every writer to use the new protocol. Published npm
`patchling <=0.3.1` and Python `patchling <=0.9.4` ignore these claims and can
overwrite newer entries. While any older writer remains active, give upgraded
clients separate cache files, such as `.patchling-cache-node.json` and
`.patchling-cache-python.json`, or disable disk caching. Stop all processes using
the old file before copying it to a new path. Upgrading one client does not
upgrade the others.

Older clients can still read the version-1 file. Network/distributed filesystems,
cache-path aliases, and external deletion or modification of active claims are
outside this local-filesystem coordination contract. A loaded instance is an
in-memory snapshot; reopen it (or successfully flush local changes) to see other
writers' new records.

Node also serializes flush calls on the same instance. A `put` during async I/O
stays dirty until a subsequent flush, so an older pending flush cannot erase it.
Python keeps its existing per-instance thread lock around each flush.

The Node regression suite can run an actual mixed-language process test with
`PATCHLING_PY_SOURCE` pointing to a Python source checkout and
`PATCHLING_PYTHON` selecting its Python interpreter. Without that optional
checkout, independent-process coverage still runs and the mixed-language check
is explicitly skipped; tests never fetch a repository or call an inference API.
