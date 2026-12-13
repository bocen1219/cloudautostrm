import { http } from '@/api/http'

export interface OpenListDrivePluginStatus {
  feature_enabled: boolean
  plugin_enabled: boolean
}

export interface OpenListMountItem {
  path: string
  name: string
  native_drive_hint: boolean
}

export interface OpenListMountListResult {
  ok: boolean
  base_url: string
  mounts: OpenListMountItem[]
}

export async function fetchOpenListDrivePluginStatus(): Promise<OpenListDrivePluginStatus> {
  const { data } = await http.get<OpenListDrivePluginStatus>('/openlist/drive-plugin', {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function listOpenListMounts(
  payload: {
    base_url?: string
    token?: string
    username?: string
    password?: string
    account_id?: number
  },
  options?: { signal?: AbortSignal },
): Promise<OpenListMountListResult> {
  const { data } = await http.post<OpenListMountListResult>('/openlist/drive-plugin/list-mounts', payload, {
    headers: { 'X-Silent-Toast': '1' },
    signal: options?.signal,
  })
  return data
}
