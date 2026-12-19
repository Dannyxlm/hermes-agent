// `@assistant-ui/tap@0.9.8` inserts newly created child fibers into its `fibers`
// Map during render (with `isMounted: false`) and commits them in an effect.
// Its `delete` branch already guards `if (state.fiber.isMounted)` before
// calling `unmountResourceFiber`, but its unmount cleanup and remount branches
// omit that guard — so if an error boundary tears down a subtree whose render
// aborted before commit (e.g. a keyed tool part or message shifting index/id),
// passive cleanup throws "Tried to unmount a fiber that is already unmounted",
// escalating past `MessageRenderBoundary` to crash the entire workspace pane.
export const TAP_UNMOUNT_GUARD_FILES =
  /[\\/]@assistant-ui[\\/]tap[\\/]dist[\\/]hooks[\\/](?:useResources|useResource|useTapHost)\.js$/

const UNGUARDED_FIBER_UNMOUNT_RE = /(?<!isMounted\)\s|isMounted\s&&\s)unmountResourceFiber\(fiber\)/g
const UNGUARDED_STATE_FIBER_UNMOUNT_RE = /(?<!isMounted\)\s|isMounted\s&&\s)unmountResourceFiber\(state\.fiber\)/g

export function isTapUnmountGuardTarget(id) {
  return TAP_UNMOUNT_GUARD_FILES.test(id.split('?')[0])
}

export function transformAssistantUiTapUnmount(code) {
  let replacements = 0

  const patched = code
    .replaceAll(UNGUARDED_FIBER_UNMOUNT_RE, () => {
      replacements += 1

      return '(fiber.isMounted && unmountResourceFiber(fiber))'
    })
    .replaceAll(UNGUARDED_STATE_FIBER_UNMOUNT_RE, () => {
      replacements += 1

      return '(state.fiber.isMounted && unmountResourceFiber(state.fiber))'
    })

  return { code: patched, replacements }
}

export function patchAssistantUiTapUnmount(command) {
  let isBuild = command === 'build'
  let totalReplacements = 0
  let matchedTargetFiles = 0
  const unmatchedTargetFiles = []

  return {
    name: 'hermes:patch-assistant-ui-tap-unmount',
    configResolved(config) {
      isBuild = config.command === 'build'
    },
    buildStart() {
      totalReplacements = 0
      matchedTargetFiles = 0
      unmatchedTargetFiles.length = 0
    },
    transform(code, id) {
      if (!isTapUnmountGuardTarget(id)) {
        return null
      }

      matchedTargetFiles += 1
      const result = transformAssistantUiTapUnmount(code)

      if (result.replacements === 0) {
        unmatchedTargetFiles.push(id.split('?')[0])

        return null
      }

      totalReplacements += result.replacements

      return { code: result.code, map: null }
    },
    buildEnd(err) {
      if (err || !isBuild) {
        return
      }

      if (totalReplacements === 0 || unmatchedTargetFiles.length > 0) {
        const detail =
          matchedTargetFiles === 0
            ? 'no @assistant-ui/tap hook files matched TAP_UNMOUNT_GUARD_FILES'
            : `0 unguarded unmountResourceFiber() call sites matched in: ${unmatchedTargetFiles.join(', ')}`

        throw new Error(
          `[hermes:patch-assistant-ui-tap-unmount] Expected @assistant-ui/tap unmount guard patch did not apply during build (${detail}). ` +
            'Inspect @assistant-ui/tap upstream changes and update or remove this patch.'
        )
      }
    }
  }
}
