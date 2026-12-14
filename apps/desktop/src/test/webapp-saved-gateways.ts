import type { DesktopConnectionsRegistry, DesktopRegistryConnection } from '@/global'

const LOCAL: DesktopRegistryConnection = {
  id: 'local',
  kind: 'local',
  label: 'Hub',
  tokenPreview: null,
  tokenSet: false
}

export const MINI: DesktopRegistryConnection = {
  authMode: 'token',
  headerNames: [],
  id: 'mini',
  kind: 'remote',
  label: 'Mini',
  tokenPreview: '...abcdef',
  tokenSet: true,
  url: 'https://mini.example.ts.net'
}

export const SSH_BOX: DesktopRegistryConnection = {
  host: 'box.example',
  id: 'box',
  kind: 'ssh',
  label: 'Work Box',
  port: 2222,
  tokenPreview: null,
  tokenSet: false,
  user: 'operator'
}

export const registryWith = (rows: DesktopRegistryConnection[]): DesktopConnectionsRegistry => ({
  connections: [LOCAL, ...rows],
  lastUsed: 'local',
  launchMode: 'primary',
  primary: 'local',
  secureTokenStorage: true,
  version: 2
})
