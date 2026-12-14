// A newly published runtime can mount several composers before the explicit
// first send finishes journaling. Their optional reads share the gateway's
// serial lane with prompt.submit. Hold only those mount effects, never an
// explicit command, attachment, approval or submit-time check.
const pending = new Map<string, { ready: Promise<void>; release: () => void }>()

export function prioritizeFirstPrompt(runtimeId: string) {
  if (pending.has(runtimeId)) { return }

  let resolve!: () => void
  const ready = new Promise<void>(done => { resolve = done })
  const release = () => {
    clearTimeout(timer)
    pending.delete(runtimeId)
    resolve()
  }

  // A canceled submit, long upload or lost receipt must not strand controls.
  const timer = setTimeout(release, 1_000)
  pending.set(runtimeId, { ready, release })
}

export function finishFirstPrompt(runtimeId: string | null) {
  if (runtimeId) { pending.get(runtimeId)?.release() }
}

/** Returns a React effect cleanup. A remounted or switched pane drops its own pending read. */
export function afterFirstPrompt(runtimeId: string | null | undefined, read: () => void) {
  const hold = runtimeId && pending.get(runtimeId)

  if (!hold) {
    read()

    return
  }

  let disposed = false
  void hold.ready.then(() => {
    if (!disposed) { read() }
  })

  return () => { disposed = true }
}
