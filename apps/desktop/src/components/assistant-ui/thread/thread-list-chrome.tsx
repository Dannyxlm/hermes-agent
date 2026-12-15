import { cn } from '@/lib/utils'

// Secondary windows hide the titlebar chrome, so the scroller runs to
// the window's top edge and streamed text slides up under the OS
// traffic lights. Content padding alone scrolls away with the text — a
// fixed opaque strip (the titlebar's drag region) masks anything behind
// it and keeps the window draggable, matching the main window's header.
// NB: CSS calc() requires whitespace around the +/- operator. This string is
// assigned verbatim to the --sticky-human-top inline style below (it does not
// go through Tailwind, which would auto-space it), so the spaces are load-
// bearing — without them the declaration is invalid, gets dropped, and the
// sticky user bubble falls back to its ~4px default and slides under the OS
// traffic lights.
export const SECONDARY_TITLEBAR_GAP = 'calc(var(--titlebar-height) + 0.75rem)'

export function SecondaryTitlebarStrip() {
  return (
    <div
      aria-hidden="true"
      className="absolute inset-x-0 top-0 z-10 h-(--titlebar-height) bg-background [-webkit-app-region:drag]"
    />
  )
}

export function TranscriptEdgeButton({
  label,
  marginClass,
  onClick,
  visible
}: {
  label: string
  marginClass: string
  onClick: () => void
  visible: boolean
}) {
  if (!visible) {
    return null
  }

  return (
    <button
      className={cn(
        'mx-auto rounded-full border border-border/65 bg-(--composer-fill) px-3 py-1 text-xs text-muted-foreground hover:text-foreground',
        marginClass
      )}
      onClick={onClick}
      type="button"
    >
      {label}
    </button>
  )
}
