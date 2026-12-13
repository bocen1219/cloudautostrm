import { computed } from 'vue'
import { useDriveAccountsQuery } from '@/hooks/queries/extensions'
import type { DriveAccountItem } from '@/types/extensions'

export type DriveTopologyMode = 'empty' | 'single' | 'multi_same_drive' | 'multi_cross_drive'

export interface DriveTopologySnapshot {
  mode: DriveTopologyMode
  enabledAccounts: DriveAccountItem[]
  enabledStorageAccounts: DriveAccountItem[]
  singleStorageAccount: DriveAccountItem | null
  enabledDriveTypes: string[]
  has123Account: boolean
  hasQuarkAccount: boolean
  hasGuangyaAccount: boolean
  hasNonStandaloneRole: boolean
}

export function computeDriveTopology(accounts: DriveAccountItem[] | null | undefined): DriveTopologySnapshot {
  const list = Array.isArray(accounts) ? accounts : []
  const enabledAccounts = list.filter((acc) => Boolean(acc?.enabled))
  const enabledStorageAccounts = enabledAccounts.filter((acc) => {
    const r = String(acc.account_role || 'standalone').trim().toLowerCase()
    return r !== 'sub_player' && r !== 'cas_backup'
  })
  const driveTypeSet = new Set(
    enabledAccounts
      .map((acc) => String(acc.drive_type || '').trim().toLowerCase())
      .filter(Boolean),
  )
  const enabledDriveTypes = Array.from(driveTypeSet)
  const has123Account = list.some((acc) => String(acc?.drive_type || '').trim().toLowerCase() === '123pan')
  const hasQuarkAccount = list.some((acc) => {
    const dt = String(acc?.drive_type || '').trim().toLowerCase()
    return dt === 'quark' || dt === 'uc'
  })
  const hasGuangyaAccount = list.some((acc) => String(acc?.drive_type || '').trim().toLowerCase() === 'guangya')
  const hasNonStandaloneRole = enabledAccounts.some(
    (acc) => String(acc.account_role || 'standalone').trim().toLowerCase() !== 'standalone',
  )

  let mode: DriveTopologyMode = 'empty'
  if (enabledAccounts.length === 0) {
    mode = 'empty'
  } else if (enabledAccounts.length === 1 && !hasNonStandaloneRole) {
    mode = 'single'
  } else if (enabledDriveTypes.length <= 1) {
    mode = 'multi_same_drive'
  } else {
    mode = 'multi_cross_drive'
  }

  return {
    mode,
    enabledAccounts,
    enabledStorageAccounts,
    singleStorageAccount: enabledStorageAccounts.length === 1 ? enabledStorageAccounts[0] : null,
    enabledDriveTypes,
    has123Account,
    hasQuarkAccount,
    hasGuangyaAccount,
    hasNonStandaloneRole,
  }
}

export function useDriveTopologyMode() {
  const { data, isLoading } = useDriveAccountsQuery()
  const isReady = computed(() => !isLoading.value && data.value !== undefined)
  const snapshot = computed(() => computeDriveTopology(data.value))

  return {
    isReady,
    mode: computed(() => snapshot.value.mode),
    enabledAccounts: computed(() => snapshot.value.enabledAccounts),
    enabledStorageAccounts: computed(() => snapshot.value.enabledStorageAccounts),
    singleStorageAccount: computed(() => snapshot.value.singleStorageAccount),
    enabledDriveTypes: computed(() => snapshot.value.enabledDriveTypes),
    has123Account: computed(() => snapshot.value.has123Account),
    hasQuarkAccount: computed(() => snapshot.value.hasQuarkAccount),
    hasGuangyaAccount: computed(() => snapshot.value.hasGuangyaAccount),
    hasNonStandaloneRole: computed(() => snapshot.value.hasNonStandaloneRole),
  }
}
