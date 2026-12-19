import type { Plugin } from 'vite'

export const TAP_UNMOUNT_GUARD_FILES: RegExp

export interface TapUnmountTransformResult {
  code: string
  replacements: number
}

export function isTapUnmountGuardTarget(id: string): boolean
export function transformAssistantUiTapUnmount(code: string): TapUnmountTransformResult
export function patchAssistantUiTapUnmount(command?: string): Plugin
