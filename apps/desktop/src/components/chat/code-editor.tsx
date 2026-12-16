import type * as CodeMirrorCommands from '@codemirror/commands'
import type * as CodeMirrorLanguage from '@codemirror/language'
import type * as CodeMirrorLanguageData from '@codemirror/language-data'
import type * as CodeMirrorState from '@codemirror/state'
import type { Compartment } from '@codemirror/state'
import type * as CodeMirrorView from '@codemirror/view'
import type { EditorView } from '@codemirror/view'
import { type RefObject, useEffect, useRef, useState } from 'react'

import { tryFormatJson } from '@/lib/json-format'
import { cn } from '@/lib/utils'
import { useTheme } from '@/themes/context'

import type * as CodeEditorTheme from './code-editor-theme'

type CodeMirrorRuntime = {
  commands: typeof CodeMirrorCommands
  language: typeof CodeMirrorLanguage
  languageData: typeof CodeMirrorLanguageData
  state: typeof CodeMirrorState
  view: typeof CodeMirrorView
  theme: typeof CodeEditorTheme
  layoutTheme: ReturnType<typeof EditorView.theme>
  framedTheme: ReturnType<typeof EditorView.theme>
}

let codeMirrorPromise: Promise<CodeMirrorRuntime> | null = null

function loadCodeMirror(): Promise<CodeMirrorRuntime> {
  if (!codeMirrorPromise) {
    codeMirrorPromise = Promise.all([
      import('@codemirror/commands'),
      import('@codemirror/language'),
      import('@codemirror/language-data'),
      import('@codemirror/state'),
      import('@codemirror/view'),
      import('./code-editor-theme')
    ])
      .then(([commands, language, languageData, state, view, theme]) => ({
        commands,
        language,
        languageData,
        state,
        view,
        theme,
        layoutTheme: createLayoutTheme(view.EditorView),
        framedTheme: view.EditorView.theme({ '.cm-line': { padding: '0' } })
      }))
      .catch(error => {
        // Reset on transient chunk failure so remounting or reopening can retry.
        codeMirrorPromise = null

        throw error
      })
  }

  return codeMirrorPromise
}

type FormatOutcome = { ok: true } | { ok: false; error: string }

function applyFormatJson(view: EditorView, onError?: (error: string) => void): FormatOutcome {
  const text = view.state.doc.toString()
  const result = tryFormatJson(text)

  if (!result.ok) {
    onError?.(result.error)

    return result
  }

  if (result.text !== text) {
    view.dispatch({ changes: { from: 0, insert: result.text, to: view.state.doc.length } })
  }

  return { ok: true }
}

/** Imperative surface for callers that drive selection from outside (e.g. a
 *  config list focusing its block in the document). */
export interface CodeEditorApi {
  focus: () => void
  formatJson: () => FormatOutcome
  setCursor: (pos: number) => void
}

interface CodeEditorProps {
  apiRef?: RefObject<CodeEditorApi | null>
  className?: string
  /** Read-only: block edits (e.g. while a save is in flight) without unmounting. */
  disabled?: boolean
  /** Mod-Shift-F + `apiRef.formatJson()`. In-memory JSON docs only. */
  formatJson?: boolean
  /**
   * Standalone chrome: rounded border on an outer shell. The CodeMirror surface
   * inside is identical to pane previews (no extra inset). Off by default.
   */
  framed?: boolean
  filePath: string
  /** Character range to wash with a subtle background (the "you are here" block). */
  highlight?: null | { from: number; to: number }
  // Read once at mount. To load a different file or discard edits, remount the
  // component (give it a new React `key`) rather than pushing a new value in.
  initialValue: string
  onCancel?: () => void
  onChange: (value: string) => void
  /** Button or Mod-Shift-F. */
  onFormatJsonError?: (error: string) => void
  /** Fires with the primary cursor offset whenever the selection moves. */
  onCursorChange?: (pos: number) => void
  onSave?: () => void
}

// Focus treatment for the active range: a subtle wash on its lines, and
// everything OUTSIDE dimmed — the document recedes so the block you're in
// reads as "you are here".
function blockHighlight(viewMod: typeof CodeMirrorView, range: { from: number; to: number }) {
  return viewMod.EditorView.decorations.compute([], state => {
    const clamp = (pos: number) => Math.max(0, Math.min(pos, state.doc.length))
    const active = viewMod.Decoration.line({ class: 'cm-hermes-active-block' })
    // Inline style, not a theme class: theme rules are scoped per-extension
    // and line opacity must never lose that fight.
    const dimmed = viewMod.Decoration.line({ attributes: { style: 'opacity:0.5;transition:opacity 120ms ease-out' } })
    const first = state.doc.lineAt(clamp(range.from)).number
    const last = state.doc.lineAt(clamp(range.to)).number
    const marks = []

    for (let n = 1; n <= state.doc.lines; n++) {
      marks.push((n >= first && n <= last ? active : dimmed).range(state.doc.line(n).from))
    }

    return viewMod.Decoration.set(marks)
  })
}

function baseName(filePath: string): string {
  const cleaned = filePath.replace(/[\\/]+$/, '')

  return (
    cleaned
      .slice(cleaned.lastIndexOf('/') + 1)
      .split('\\')
      .pop() ?? cleaned
  )
}

// Mirror SourceView's geometry/typography 1:1 so toggling preview⇄edit never
// shifts the file. CM's base stylesheet targets some of these with two-class
// selectors (e.g. `.cm-lineNumbers .cm-gutterElement`) that out-specify a bare
// `.cm-gutterElement` rule, so we match that specificity to win. SourceView
// reference: font var(--font-mono)/0.7rem/400, 1.25rem rows, gutter w-9 + pr-2
// (muted/55), code 0.625rem line inset.
const MONO_FONT = 'var(--font-mono)'
const ROW_HEIGHT = '1.25rem'
const CODE_SIZE = '0.7rem'
const GUTTER_COLOR = 'color-mix(in oklab, var(--muted-foreground) 55%, transparent)'

function createLayoutTheme(EditorViewCtor: typeof EditorView) {
  return EditorViewCtor.theme({
    '&': {
      WebkitFontSmoothing: 'antialiased',
      backgroundColor: 'transparent',
      height: '100%'
    },
    // CM's base theme ships `.cm-content { padding: 4px 0 }` (~5px top/bottom).
    // Zero it explicitly so pane + framed interiors match SourceView flush-top.
    '.cm-content': {
      fontFamily: MONO_FONT,
      fontSize: CODE_SIZE,
      fontWeight: '400',
      lineHeight: ROW_HEIGHT,
      padding: '0',
      paddingBottom: '0',
      paddingTop: '0'
    },
    '.cm-gutters': {
      backgroundColor: 'transparent',
      border: 'none',
      color: GUTTER_COLOR,
      fontFamily: MONO_FONT,
      fontSize: CODE_SIZE
    },
    // Two-class selector to beat CM's base `.cm-lineNumbers .cm-gutterElement`.
    '.cm-lineNumbers .cm-gutterElement': {
      boxSizing: 'border-box',
      fontVariantNumeric: 'tabular-nums',
      fontWeight: '400',
      lineHeight: ROW_HEIGHT,
      minWidth: '2.25rem',
      padding: '0 0.5rem 0 0',
      textAlign: 'right'
    },
    '.cm-line': {
      fontFamily: MONO_FONT,
      fontSize: CODE_SIZE,
      fontWeight: '400',
      lineHeight: ROW_HEIGHT,
      padding: '0 0.625rem'
    },
    '.cm-scroller': {
      fontFamily: MONO_FONT,
      fontSize: CODE_SIZE,
      lineHeight: ROW_HEIGHT,
      overflow: 'auto'
    },
    '.cm-hermes-active-block': {
      backgroundColor: 'color-mix(in srgb, var(--dt-foreground) 5%, transparent)'
    }
  })
}

// A deliberately small CodeMirror 6 surface for *spot edits* — not an IDE: line
// numbers, history, selection, bracket matching, syntax highlighting. No fold
// gutter, autocomplete, or active-line chrome, so it reads like the preview it
// replaces. It owns its own buffer; the parent tracks dirty via `onChange` and
// resets by remounting. ⌘/Ctrl+S and ⌘/Ctrl+Enter save; Esc cancels; the app's
// light/dark mode is followed live without losing the cursor.
export function CodeEditor({
  apiRef,
  className,
  disabled = false,
  formatJson = false,
  framed = false,
  filePath,
  highlight,
  initialValue,
  onCancel,
  onChange,
  onCursorChange,
  onFormatJsonError,
  onSave
}: CodeEditorProps) {
  const { resolvedMode } = useTheme()
  const hostRef = useRef<HTMLDivElement | null>(null)
  const viewRef = useRef<EditorView | null>(null)
  const cmRef = useRef<CodeMirrorRuntime | null>(null)
  const languageConf = useRef<Compartment | null>(null)
  const themeConf = useRef<Compartment | null>(null)
  const highlightConf = useRef<Compartment | null>(null)
  const editableConf = useRef<Compartment | null>(null)
  const [editorReady, setEditorReady] = useState(false)
  const onCancelRef = useRef(onCancel)
  const onChangeRef = useRef(onChange)
  const onCursorChangeRef = useRef(onCursorChange)
  const onFormatJsonErrorRef = useRef(onFormatJsonError)
  const onSaveRef = useRef(onSave)
  const formatJsonRef = useRef(formatJson)
  onCancelRef.current = onCancel
  onChangeRef.current = onChange
  onCursorChangeRef.current = onCursorChange
  onFormatJsonErrorRef.current = onFormatJsonError
  onSaveRef.current = onSave
  formatJsonRef.current = formatJson

  // eslint-disable-next-line hermes-desktop/no-atom-mirrored-ref -- legitimate non-atom ref write (see eslint rule comment)
  useEffect(() => {
    const host = hostRef.current

    if (!host) {
      return
    }

    let cancelled = false
    let mountedView: EditorView | null = null

    void loadCodeMirror().then(cm => {
      if (cancelled) {
        return
      }

      cmRef.current = cm
      const langComp = new cm.state.Compartment()
      const themeComp = new cm.state.Compartment()
      const highlightComp = new cm.state.Compartment()
      const editableComp = new cm.state.Compartment()
      languageConf.current = langComp
      themeConf.current = themeComp
      highlightConf.current = highlightComp
      editableConf.current = editableComp

      const isDark = resolvedMode === 'dark'

      const save = () => {
        onSaveRef.current?.()

        return true
      }

      const runFormatJson = () => {
        if (!formatJsonRef.current || !viewRef.current) {
          return false
        }

        applyFormatJson(viewRef.current, error => onFormatJsonErrorRef.current?.(error))

        return true
      }

      const state = cm.state.EditorState.create({
        doc: initialValue,
        extensions: [
          // Gutter only outside framed mode — framed prose reads better flush.
          ...(framed ? [] : [cm.view.lineNumbers()]),
          cm.commands.history(),
          cm.view.drawSelection(),
          cm.language.indentOnInput(),
          cm.language.bracketMatching(),
          cm.view.keymap.of([
            ...cm.commands.defaultKeymap,
            ...cm.commands.historyKeymap,
            cm.commands.indentWithTab,
            { key: 'Mod-s', preventDefault: true, run: save },
            { key: 'Mod-Enter', preventDefault: true, run: save },
            ...(formatJson ? [{ key: 'Mod-Shift-f', preventDefault: true, run: runFormatJson }] : []),
            {
              key: 'Escape',
              run: () => {
                if (!onCancelRef.current) {
                  return false
                }

                onCancelRef.current()

                return true
              }
            }
          ]),
          langComp.of([]),
          themeComp.of(cm.theme.githubEditorTheme(isDark)),
          highlightComp.of([]),
          editableComp.of(cm.state.EditorState.readOnly.of(disabled)),
          cm.view.EditorView.updateListener.of(update => {
            if (update.docChanged) {
              onChangeRef.current(update.state.doc.toString())
            }

            if (update.selectionSet || update.docChanged) {
              onCursorChangeRef.current?.(update.state.selection.main.head)
            }
          }),
          cm.layoutTheme,
          // Standalone edits (SOUL.md, skills, memories) are prose, not code —
          // wrap long lines instead of scrolling horizontally, and drop the gutter
          // inset. Pane previews stay flush/scrolling to mirror their SourceView.
          ...(framed ? [cm.view.EditorView.lineWrapping, cm.framedTheme] : [])
        ]
      })

      const view = new cm.view.EditorView({ parent: host, state })
      mountedView = view
      viewRef.current = view

      if (apiRef) {
        apiRef.current = {
          focus: () => viewRef.current?.focus(),
          formatJson: () => {
            const current = viewRef.current

            if (!current || !formatJsonRef.current) {
              return { ok: false, error: 'JSON formatting is not enabled for this editor' }
            }

            return applyFormatJson(current)
          },
          setCursor: pos => {
            const clamped = Math.max(0, Math.min(pos, view.state.doc.length))
            view.dispatch({ scrollIntoView: true, selection: { anchor: clamped } })
            view.focus()
          }
        }
      }

      // Focus on mount so entering edit mode (button or double-click) lands the
      // caret in the buffer ready to type, no extra click required.
      view.focus()
      setEditorReady(true)
    }).catch(() => {
      // Non-fatal: transient chunk load failures reset codeMirrorPromise for retry.
    })

    return () => {
      cancelled = true
      mountedView?.destroy()
      viewRef.current = null
      setEditorReady(false)

      if (apiRef) {
        apiRef.current = null
      }
    }
    // Created once per mount; the parent remounts (via `key`) to load a new
    // file or discard. Theme/language are applied reactively below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // Load + apply syntax highlighting for the file's language (lazy per language).
  useEffect(() => {
    const cm = cmRef.current
    const langComp = languageConf.current

    if (!editorReady || !cm || !langComp) {
      return
    }

    let cancelled = false
    const description = cm.language.LanguageDescription.matchFilename(cm.languageData.languages, baseName(filePath))

    if (!description) {
      viewRef.current?.dispatch({ effects: langComp.reconfigure([]) })

      return
    }

    void description.load().then(support => {
      if (!cancelled && viewRef.current) {
        viewRef.current.dispatch({ effects: langComp.reconfigure(support) })
      }
    })

    return () => {
      cancelled = true
    }
  }, [editorReady, filePath])

  useEffect(() => {
    const cm = cmRef.current
    const themeComp = themeConf.current

    if (!editorReady || !cm || !themeComp) {
      return
    }

    viewRef.current?.dispatch({
      effects: themeComp.reconfigure(cm.theme.githubEditorTheme(resolvedMode === 'dark'))
    })
  }, [editorReady, resolvedMode])

  const highlightFrom = highlight?.from
  const highlightTo = highlight?.to

  useEffect(() => {
    const cm = cmRef.current
    const highlightComp = highlightConf.current

    if (!editorReady || !cm || !highlightComp) {
      return
    }

    viewRef.current?.dispatch({
      effects: highlightComp.reconfigure(
        highlightFrom !== undefined && highlightTo !== undefined
          ? blockHighlight(cm.view, { from: highlightFrom, to: highlightTo })
          : []
      )
    })
  }, [editorReady, highlightFrom, highlightTo])

  useEffect(() => {
    const cm = cmRef.current
    const editableComp = editableConf.current

    if (!editorReady || !cm || !editableComp) {
      return
    }

    viewRef.current?.dispatch({ effects: editableComp.reconfigure(cm.state.EditorState.readOnly.of(disabled)) })
  }, [editorReady, disabled])

  if (!framed) {
    return <div className={cn('h-full min-h-0 overflow-hidden', className)} ref={hostRef} />
  }

  // Border on the shell only — inner body matches preview-file / DetailPane:
  // <div className="min-h-0 flex-1 overflow-hidden"><CodeEditor /></div>
  return (
    <div
      className={cn(
        'flex h-full min-h-0 flex-col overflow-hidden rounded-md border border-(--ui-stroke-tertiary)',
        className
      )}
    >
      {/* Padding lives on the CM *mount node* itself — outside CodeMirror's
          DOM entirely, so its `.cm-content { padding: 0 }` can't fight it. This
          is why every prior attempt (Tailwind on .cm-content, scroller padding)
          lost: they targeted CM-owned nodes. This div isn't one. */}
      <div className="min-h-0 flex-1 overflow-hidden p-2" ref={hostRef} />
    </div>
  )
}
