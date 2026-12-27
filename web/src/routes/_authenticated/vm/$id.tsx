import { createFileRoute, getRouteApi } from '@tanstack/react-router'
import { VmDetailPage } from '@/features/vm/detail-page'
import { vmQueryOptions } from '@/features/vm/queries'
import { needsSlotLookup, type SlotSource } from '@/features/vm/slot-route'

const vmRoute = getRouteApi('/_authenticated/vm/$id')

export const Route = createFileRoute('/_authenticated/vm/$id')({
  validateSearch: (
    search: Record<string, unknown>
  ): { source?: SlotSource } => ({
    source:
      search.source === 'terminal' || search.source === 'managed'
        ? search.source
        : undefined,
  }),
  loaderDeps: ({ search }) => ({ source: search.source }),
  loader: ({ context, params, deps }) => {
    // 防止预加载把终端编号发给同名的托管槽。
    if (needsSlotLookup(params.id, deps.source)) return
    void context.queryClient
      .ensureQueryData(vmQueryOptions(params.id))
      .catch(() => undefined)
  },
  component: function VmDetailRoute() {
    const { source } = vmRoute.useSearch()
    return <VmDetailPage source={source} />
  },
})
